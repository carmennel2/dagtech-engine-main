"""
On-chain Settlement Worker.

Bridges the off-chain arb engine to the on-chain StrategyVault
on BlockDAG. At each epoch:
  1. Calculates total NAV from exchange balances
  2. Calls vault.settleEpoch(newNAV) on BlockDAG chain
  3. Also feeds the Evolution settlement API on AWS

Uses ethers-equivalent via web3.py / eth_account for BlockDAG
(which is EVM-compatible, chain ID 1043 testnet / 1404 mainnet).
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from eth_account import Account
from eth_account.signers.local import LocalAccount
from web3 import Web3
from web3.middleware import ExtraDataToPOAMiddleware

from .exchange_connector import ExchangePool, BDAG_SYMBOL

logger = logging.getLogger(__name__)

# ── Vault ABI (settleEpoch + views) ──────────────────────────────
# Minimal ABI for the functions we need
VAULT_ABI = json.loads("""[
    {
        "inputs": [{"internalType": "uint256", "name": "newNav", "type": "uint256"}],
        "name": "settleEpoch",
        "outputs": [],
        "stateMutability": "nonpayable",
        "type": "function"
    },
    {
        "inputs": [],
        "name": "nav",
        "outputs": [{"internalType": "uint256", "name": "", "type": "uint256"}],
        "stateMutability": "view",
        "type": "function"
    },
    {
        "inputs": [],
        "name": "currentEpoch",
        "outputs": [{"internalType": "uint256", "name": "", "type": "uint256"}],
        "stateMutability": "view",
        "type": "function"
    },
    {
        "inputs": [],
        "name": "sharePrice",
        "outputs": [{"internalType": "uint256", "name": "", "type": "uint256"}],
        "stateMutability": "view",
        "type": "function"
    },
    {
        "inputs": [],
        "name": "totalSupply",
        "outputs": [{"internalType": "uint256", "name": "", "type": "uint256"}],
        "stateMutability": "view",
        "type": "function"
    },
    {
        "inputs": [],
        "name": "highWaterMark",
        "outputs": [{"internalType": "uint256", "name": "", "type": "uint256"}],
        "stateMutability": "view",
        "type": "function"
    }
]""")


@dataclass
class SettlementConfig:
    """Configuration for the settlement worker."""
    # BlockDAG network
    rpc_url: str = "https://rpc.awakening.bdagscan.com/"
    chain_id: int = 1043  # testnet; mainnet = 1404
    vault_address: str = ""
    operator_private_key: str = ""

    # Settlement schedule
    epoch_interval_secs: float = 43200  # 12 hours
    min_nav_change_pct: float = 0.01    # skip settlement if NAV changed < 0.01%

    # Evolution API (the settlement API already deployed on AWS)
    evolution_api_url: str = "http://13.220.31.241:8080"
    evolution_api_token: str = ""

    # Gas
    gas_limit: int = 300000
    gas_price_gwei: float = 500  # BlockDAG testnet gas price


class SettlementWorker:
    """
    Periodically settles epochs by:
    1. Fetching total NAV from exchange balances
    2. Calling StrategyVault.settleEpoch(newNAV) on BlockDAG
    3. Posting settlement data to the Evolution API
    """

    def __init__(self, pool: ExchangePool, config: SettlementConfig):
        self.pool = pool
        self.config = config
        self._w3: Optional[Web3] = None
        self._account: Optional[LocalAccount] = None
        self._vault = None
        self._last_settlement_time: float = 0
        self._last_nav: float = 0
        self._settlement_count: int = 0
        self._running: bool = False

    async def initialize(self) -> None:
        """Connect to BlockDAG RPC and set up contract instance."""
        self._w3 = Web3(Web3.HTTPProvider(self.config.rpc_url))

        # POA middleware for non-mainnet chains
        self._w3.middleware_onion.inject(ExtraDataToPOAMiddleware, layer=0)

        if not self._w3.is_connected():
            raise ConnectionError(f"Cannot connect to BlockDAG RPC: {self.config.rpc_url}")

        chain_id = self._w3.eth.chain_id
        logger.info(f"Connected to BlockDAG. Chain ID: {chain_id}")

        # Load operator account
        self._account = Account.from_key(self.config.operator_private_key)
        balance = self._w3.eth.get_balance(self._account.address)
        logger.info(
            f"Operator: {self._account.address} "
            f"Balance: {Web3.from_wei(balance, 'ether'):.4f} BDAG"
        )

        # Load vault contract
        self._vault = self._w3.eth.contract(
            address=Web3.to_checksum_address(self.config.vault_address),
            abi=VAULT_ABI,
        )

        # Read current state
        current_nav = self._vault.functions.nav().call()
        current_epoch = self._vault.functions.currentEpoch().call()
        share_price = self._vault.functions.sharePrice().call()

        logger.info(
            f"Vault state: epoch={current_epoch}, "
            f"NAV={Web3.from_wei(current_nav, 'mwei'):.2f} USDT, "
            f"sharePrice={Web3.from_wei(share_price, 'ether'):.6f}"
        )

    async def start(self) -> None:
        """Start the settlement loop."""
        self._running = True
        logger.info(
            f"Settlement worker started. "
            f"Epoch interval: {self.config.epoch_interval_secs}s"
        )

        while self._running:
            try:
                await self._check_and_settle()
            except Exception as e:
                logger.error(f"Settlement tick error: {e}", exc_info=True)

            await asyncio.sleep(60)  # check every minute

    async def stop(self) -> None:
        self._running = False

    async def _check_and_settle(self) -> None:
        """Check if it's time to settle and do it."""
        now = time.time()
        elapsed = now - self._last_settlement_time

        if elapsed < self.config.epoch_interval_secs:
            return

        # Calculate current NAV from exchange balances
        nav_usdt = await self._calculate_nav()
        if nav_usdt <= 0:
            logger.warning("NAV is zero, skipping settlement")
            return

        # Check if NAV changed enough to warrant settlement
        if self._last_nav > 0:
            change_pct = abs(nav_usdt - self._last_nav) / self._last_nav * 100
            if change_pct < self.config.min_nav_change_pct:
                logger.debug(f"NAV change {change_pct:.4f}% below threshold, skipping")
                return

        # Settle on-chain
        tx_hash = await self._settle_epoch_onchain(nav_usdt)

        if tx_hash:
            self._last_settlement_time = now
            self._last_nav = nav_usdt
            self._settlement_count += 1

            logger.info(
                f"Epoch settled #{self._settlement_count}. "
                f"NAV: ${nav_usdt:.2f} USDT. TX: {tx_hash}"
            )

    async def _calculate_nav(self) -> float:
        """
        Calculate total NAV across all exchanges.
        NAV = sum of (USDT balance + BDAG balance * BDAG price) on each exchange.
        """
        balances = await self.pool.fetch_all_balances()
        books = await self.pool.fetch_all_order_books(BDAG_SYMBOL)

        # Use average mid-price across exchanges for BDAG valuation
        mid_prices = []
        for book in books:
            if book.best_bid and book.best_ask:
                mid = (book.best_bid.price + book.best_ask.price) / 2
                mid_prices.append(mid)

        if not mid_prices:
            logger.warning("No price data available for NAV calculation")
            return 0

        bdag_price = sum(mid_prices) / len(mid_prices)

        total_nav = 0.0
        for bal in balances:
            usdt_val = bal.usdt_total
            bdag_val = bal.bdag_total * bdag_price
            total_nav += usdt_val + bdag_val

        return total_nav

    async def _settle_epoch_onchain(self, nav_usdt: float) -> Optional[str]:
        """
        Call StrategyVault.settleEpoch(newNAV) on BlockDAG.
        NAV is in USDT with 6 decimals (USDT standard).
        """
        try:
            # Convert USDT to on-chain units (6 decimals for USDT / mwei)
            nav_onchain = Web3.to_wei(nav_usdt, "mwei")  # 1 USDT = 1e6

            # Build transaction
            nonce = self._w3.eth.get_transaction_count(self._account.address)
            tx = self._vault.functions.settleEpoch(nav_onchain).build_transaction({
                "chainId": self.config.chain_id,
                "gas": self.config.gas_limit,
                "gasPrice": Web3.to_wei(self.config.gas_price_gwei, "gwei"),
                "nonce": nonce,
            })

            # Sign and send
            signed = self._w3.eth.account.sign_transaction(tx, self.config.operator_private_key)
            tx_hash = self._w3.eth.send_raw_transaction(signed.raw_transaction)

            # Wait for receipt
            receipt = self._w3.eth.wait_for_transaction_receipt(tx_hash, timeout=60)

            if receipt["status"] == 1:
                return tx_hash.hex()
            else:
                logger.error(f"Settlement tx reverted: {tx_hash.hex()}")
                return None

        except Exception as e:
            logger.error(f"On-chain settlement failed: {e}", exc_info=True)
            return None

    async def force_settle(self) -> Optional[str]:
        """Manually trigger a settlement (exposed via API)."""
        nav = await self._calculate_nav()
        if nav <= 0:
            return None
        return await self._settle_epoch_onchain(nav)

    def get_status(self) -> dict:
        """Return settlement worker status."""
        current_epoch = 0
        on_chain_nav = 0
        share_price = 0

        if self._vault:
            try:
                current_epoch = self._vault.functions.currentEpoch().call()
                on_chain_nav = float(Web3.from_wei(
                    self._vault.functions.nav().call(), "mwei"
                ))
                share_price = float(Web3.from_wei(
                    self._vault.functions.sharePrice().call(), "ether"
                ))
            except Exception:
                pass

        return {
            "running": self._running,
            "settlements": self._settlement_count,
            "last_settlement": self._last_settlement_time,
            "last_nav_usdt": round(self._last_nav, 2),
            "on_chain": {
                "epoch": current_epoch,
                "nav_usdt": round(on_chain_nav, 2),
                "share_price": round(share_price, 6),
                "vault": self.config.vault_address,
                "chain_id": self.config.chain_id,
            },
        }
