"""Address suggester for email inbox.

Scans inbox and identifies frequently-contacted addresses.
Outputs sorted by email count to a txt file for easy review and blocking.

Features:
- Connects to IMAP mailbox
- Counts emails per sender/recipient address
- Ranks by frequency
- Outputs suggestions to file
"""

from __future__ import annotations

import argparse
import imaplib
import logging
import os
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from email.parser import BytesParser
from email.utils import parseaddr
from typing import Optional


LOGGER = logging.getLogger("address_suggester")


@dataclass(slots=True)
class AppConfig:
    imap_host: str
    email_address: str
    password: str
    mailbox: str
    output_file: str
    port: int = 993
    min_count: int = 1
    workers: int = 6


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Analyze inbox and suggest frequently-contacted addresses.",
    )

    parser.add_argument("--imap-host", required=True, help="IMAP host, e.g. imap.gmail.com")
    parser.add_argument("--email", required=True, help="Mailbox login email")
    parser.add_argument(
        "--password-env",
        default="EMAIL_APP_PASSWORD",
        help="Environment variable holding mailbox password/app password",
    )
    parser.add_argument("--mailbox", default="INBOX", help="Mailbox/folder name")
    parser.add_argument(
        "--output-file",
        default="suggested_addresses.txt",
        help="Output file for suggested addresses",
    )
    parser.add_argument(
        "--min-count",
        type=int,
        default=1,
        help="Minimum email count to include in suggestions",
    )
    parser.add_argument("--port", type=int, default=993, help="IMAP SSL port")
    parser.add_argument(
        "--workers",
        type=int,
        default=6,
        help="Number of parallel connections (default: 6, max recommended: 10)",
    )
    parser.add_argument("--verbose", action="store_true", help="Enable debug logs")
    return parser


def setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s | %(levelname)s | %(message)s",
    )


def load_config(args: argparse.Namespace) -> AppConfig:
    password = os.getenv(args.password_env, "")
    if not password:
        raise ValueError(
            f"Missing password in env var '{args.password_env}'. "
            "Set it to your email app password first."
        )

    return AppConfig(
        imap_host=args.imap_host,
        email_address=args.email,
        password=password,
        mailbox=args.mailbox,
        output_file=args.output_file,
        port=args.port,
        min_count=args.min_count,
        workers=args.workers,
    )


class AddressSuggester:
    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.client: imaplib.IMAP4_SSL | None = None
        self.address_counts: Counter[str] = Counter()

    def connect(self) -> None:
        LOGGER.info("Connecting to IMAP host %s", self.config.imap_host)
        client = imaplib.IMAP4_SSL(self.config.imap_host, self.config.port)
        try:
            client.login(self.config.email_address, self.config.password)
        except imaplib.IMAP4.error as exc:
            err = str(exc)
            err_lower = err.lower()
            if "application-specific password required" in err_lower or "app password" in err_lower:
                raise RuntimeError(
                    "Gmail rejected login. Use a Google App Password (16 chars), not your normal account password. "
                    "Enable 2-Step Verification, create an app password, then set EMAIL_APP_PASSWORD and retry."
                ) from exc
            raise RuntimeError(f"IMAP login failed: {err}") from exc
        status, _ = client.select(self.config.mailbox)
        if status != "OK":
            raise RuntimeError(f"Failed to open mailbox: {self.config.mailbox}")
        self.client = client

    def close(self) -> None:
        if self.client is None:
            return
        try:
            self.client.close()
        except Exception:
            LOGGER.debug("Mailbox close skipped (already closed).")
        finally:
            self.client.logout()
            self.client = None

    def _extract_addresses(self, header_value: Optional[str]) -> list[str]:
        if not header_value:
            return []

        addresses: list[str] = []
        parts = [p.strip() for p in header_value.split(",")]
        for part in parts:
            _, parsed = parseaddr(part)
            candidate = parsed.strip().lower() if parsed else part.strip().lower()
            if candidate and "@" in candidate and not candidate.endswith("missionary.org"):
                addresses.append(candidate)

        return addresses

    def _create_worker_connection(self) -> imaplib.IMAP4_SSL:
        """Create a new IMAP connection for a worker thread."""
        client = imaplib.IMAP4_SSL(self.config.imap_host, self.config.port)
        try:
            client.login(self.config.email_address, self.config.password)
        except imaplib.IMAP4.error as exc:
            err = str(exc)
            err_lower = err.lower()
            if "application-specific password required" in err_lower or "app password" in err_lower:
                raise RuntimeError(
                    "Gmail rejected login. Use a Google App Password (16 chars), not your normal account password. "
                    "Enable 2-Step Verification, create an app password, then set EMAIL_APP_PASSWORD and retry."
                ) from exc
            raise RuntimeError(f"IMAP login failed: {err}") from exc
        status, _ = client.select(self.config.mailbox)
        if status != "OK":
            raise RuntimeError(f"Failed to open mailbox: {self.config.mailbox}")
        return client

    def _process_batch(self, msg_ids: list[str]) -> Counter[str]:
        """Process a batch of message IDs in a worker thread."""
        counts: Counter[str] = Counter()
        client: imaplib.IMAP4_SSL | None = None
        
        try:
            client = self._create_worker_connection()
            parser = BytesParser()
            
            for msg_id in msg_ids:
                try:
                    status, msg_data = client.fetch(msg_id, "(BODY[HEADER])")
                    if status != "OK" or not msg_data:
                        continue

                    msg_bytes = msg_data[0][1]
                    msg = parser.parsebytes(msg_bytes)

                    from_header = msg.get("From")

                    for addr in self._extract_addresses(from_header):
                        counts[addr] += 1

                except Exception as exc:
                    LOGGER.debug("Failed to parse message %s: %s", msg_id, exc)
                    continue
                    
        finally:
            if client is not None:
                try:
                    client.close()
                    client.logout()
                except Exception:
                    pass
                    
        return counts

    def scan_inbox(self) -> None:
        if self.client is None:
            raise RuntimeError("Not connected")

        LOGGER.info("Searching all messages in %s", self.config.mailbox)
        status, data = self.client.search(None, "ALL")
        if status != "OK" or not data:
            LOGGER.info("No messages found.")
            return

        msg_ids = data[0].decode("utf-8").strip().split()
        total_messages = len(msg_ids)
        LOGGER.info("Found %d messages. Analyzing with %d workers...", total_messages, self.config.workers)

        # Split message IDs into batches for parallel processing
        batch_size = max(1, total_messages // self.config.workers)
        batches = [msg_ids[i:i + batch_size] for i in range(0, total_messages, batch_size)]
        
        LOGGER.debug("Split into %d batches (avg %d messages per batch)", len(batches), batch_size)

        # Process batches in parallel
        with ThreadPoolExecutor(max_workers=self.config.workers) as executor:
            futures = [executor.submit(self._process_batch, batch) for batch in batches]
            
            completed = 0
            for future in as_completed(futures):
                try:
                    batch_counts = future.result()
                    self.address_counts.update(batch_counts)
                    completed += 1
                    if completed % max(1, len(batches) // 4) == 0:  # Report every 25%
                        LOGGER.info("Progress: %d/%d batches complete", completed, len(batches))
                except Exception as exc:
                    LOGGER.error("Batch processing failed: %s", exc)

        LOGGER.info("Analysis complete. Found %d unique addresses.", len(self.address_counts))

    def write_suggestions(self) -> int:
        if not self.address_counts:
            LOGGER.warning("No addresses found to suggest.")
            return 0

        sorted_addrs = sorted(
            self.address_counts.items(),
            key=lambda x: x[1],
            reverse=True,
        )

        filtered = [
            (addr, count)
            for addr, count in sorted_addrs
            if count >= self.config.min_count
        ]

        LOGGER.info("Writing %d suggestions to %s", len(filtered), self.config.output_file)
        with open(self.config.output_file, "w", encoding="utf-8") as f:
            f.write("# Suggested addresses by email count\n")
            f.write("# Edit to remove, then use with email_cleanup.py\n\n")
            for addr, count in filtered:
                f.write(f"{addr}  # {count} emails\n")

        return len(filtered)


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    setup_logging(args.verbose)

    try:
        config = load_config(args)
        suggester = AddressSuggester(config)
        suggester.connect()
        try:
            suggester.scan_inbox()
            count = suggester.write_suggestions()
            LOGGER.info("Success: %d addresses written.", count)
        finally:
            suggester.close()

        return 0

    except Exception as exc:
        LOGGER.error("Address suggestion failed: %s", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
