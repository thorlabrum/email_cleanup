"""Inbox cleanup utility scaffold.

Features:
- Loads a list of target addresses from a text file
- Connects to an IMAP mailbox
- Finds messages involving those addresses
- Supports dry-run preview mode (default)
- Deletes matches only when --execute is provided

This file is intentionally structured for easy expansion.
"""

from __future__ import annotations

import argparse
import imaplib
import logging
import os
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from email.utils import parseaddr
from typing import Iterable


LOGGER = logging.getLogger("email_cleanup")


@dataclass(slots=True)
class AppConfig:
	imap_host: str
	email_address: str
	password: str
	mailbox: str
	addresses_file: str
	execute: bool
	port: int = 993
	workers: int = 4


def build_parser() -> argparse.ArgumentParser:
	parser = argparse.ArgumentParser(
		description="Clean inbox messages involving specific addresses.",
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
		"--addresses-file",
		default="blocked_addresses.txt",
		help="Text file with one address per line",
	)
	parser.add_argument(
		"--execute",
		action="store_true",
		help="Actually delete messages (default is dry-run)",
	)
	parser.add_argument("--port", type=int, default=993, help="IMAP SSL port")
	parser.add_argument(
		"--workers",
		type=int,
		default=4,
		help="Number of parallel connections for searching (default: 4, max recommended: 8)",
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
		addresses_file=args.addresses_file,
		execute=args.execute,
		port=args.port,
		workers=args.workers,
	)


def load_target_addresses(path: str) -> set[str]:
	if not os.path.exists(path):
		raise FileNotFoundError(f"Addresses file not found: {path}")

	addresses: set[str] = set()
	with open(path, "r", encoding="utf-8") as f:
		for raw_line in f:
			line = raw_line.strip()
			if not line or line.startswith("#"):
				continue

			_, parsed = parseaddr(line)
			candidate = (parsed or line).strip().lower()
			if candidate:
				addresses.add(candidate)

	if not addresses:
		raise ValueError("No valid addresses found in addresses file.")

	return addresses


class EmailCleaner:
	def __init__(self, config: AppConfig, targets: set[str]) -> None:
		self.config = config
		self.targets = targets
		self.client: imaplib.IMAP4_SSL | None = None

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

	def _search_by_header(self, header: str, value: str) -> list[str]:
		if self.client is None:
			raise RuntimeError("Not connected")

		status, data = self.client.search(None, "HEADER", header, f'"{value}"')
		if status != "OK" or not data:
			return []

		raw_ids = data[0].decode("utf-8").strip()
		return raw_ids.split() if raw_ids else []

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

	def _search_address(self, address: str) -> set[str]:
		"""Search for a single address across all headers using a separate connection."""
		found_ids: set[str] = set()
		client: imaplib.IMAP4_SSL | None = None
		
		try:
			client = self._create_worker_connection()
			
			for header in ["FROM", "TO", "CC", "BCC"]:
				try:
					status, data = client.search(None, "HEADER", header, f'"{address}"')
					if status == "OK" and data:
						raw_ids = data[0].decode("utf-8").strip()
						if raw_ids:
							found_ids.update(raw_ids.split())
				except Exception as exc:
					LOGGER.debug("Search failed for %s in %s: %s", address, header, exc)
					continue
					
		finally:
			if client is not None:
				try:
					client.close()
					client.logout()
				except Exception:
					pass
					
		return found_ids

	def find_message_ids(self) -> list[str]:
		if self.client is None:
			raise RuntimeError("Not connected")

		found_ids: set[str] = set()
		target_list = list(self.targets)

		if len(target_list) == 1 or self.config.workers == 1:
			# Single-threaded for one address or if workers=1
			for addr in target_list:
				LOGGER.debug("Searching for address: %s", addr)
				found_ids.update(self._search_by_header("FROM", addr))
				found_ids.update(self._search_by_header("TO", addr))
				found_ids.update(self._search_by_header("CC", addr))
				found_ids.update(self._search_by_header("BCC", addr))
		else:
			# Multithreaded for multiple addresses
			LOGGER.info("Searching for %d addresses with %d workers...", len(target_list), self.config.workers)
			with ThreadPoolExecutor(max_workers=self.config.workers) as executor:
				futures = {executor.submit(self._search_address, addr): addr for addr in target_list}
				
				completed = 0
				for future in as_completed(futures):
					addr = futures[future]
					try:
						addr_ids = future.result()
						found_ids.update(addr_ids)
						completed += 1
						LOGGER.debug("Searched %s: found %d messages (%d/%d complete)", addr, len(addr_ids), completed, len(target_list))
					except Exception as exc:
						LOGGER.error("Search failed for %s: %s", addr, exc)

		sorted_ids = sorted(found_ids, key=lambda x: int(x))
		LOGGER.info("Found %d matching messages.", len(sorted_ids))
		return sorted_ids

	def delete_messages(self, msg_ids: Iterable[str]) -> int:
		if self.client is None:
			raise RuntimeError("Not connected")

		deleted = 0
		for msg_id in msg_ids:
			if self.config.execute:
				status, _ = self.client.store(msg_id, "+FLAGS", "\\Deleted")
				if status == "OK":
					deleted += 1
			else:
				LOGGER.info("[DRY-RUN] Would delete message id=%s", msg_id)
				deleted += 1

		if self.config.execute and deleted > 0:
			self.client.expunge()
			LOGGER.info("Expunged mailbox. %d messages deleted.", deleted)
		elif not self.config.execute:
			LOGGER.info("Dry-run complete. %d messages would be deleted.", deleted)

		return deleted


def main() -> int:
	parser = build_parser()
	args = parser.parse_args()
	setup_logging(args.verbose)

	try:
		config = load_config(args)
		targets = load_target_addresses(config.addresses_file)
		LOGGER.info("Loaded %d target address(es).", len(targets))

		cleaner = EmailCleaner(config, targets)
		cleaner.connect()
		try:
			msg_ids = cleaner.find_message_ids()
			cleaner.delete_messages(msg_ids)
		finally:
			cleaner.close()

		return 0

	except Exception as exc:
		LOGGER.error("Cleanup failed: %s", exc)
		return 1


if __name__ == "__main__":
	raise SystemExit(main())
