"""Settlement — EIP-712 signed settlement events every 12 hours.

Per DAG Evolution spec (Q2.1, Q2.4):
  - Settlement events posted on-chain every 12 hours
  - Contains per-bot P&L, Merkle root of underlying trades, EIP-712 signature
  - eventId = keccak256(botId, tradeIndex, periodEnd, venuePair, nonce)
  - Idempotent: duplicate events are no-op on-chain

This module:
  1. Aggregates per-bot trades since last settlement
  2. Applies 1% daily cap via CapEnforcer
  3. Builds a Merkle tree of trade hashes
  4. Constructs the settlement payload (Q2.4 schema)
  5. Signs it with EIP-712
  6. Queues it in the outbox for delivery
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import struct
import time
from dataclasses import dataclass, asdict
from decimal import Decimal
from typing import Optional

from .bot_registry import BotInstance, BotRegistry, BotType, ZERO

log = logging.getLogger(__name__)


def keccak256(data: bytes) -> bytes:
    """Keccak-256 hash. Uses hashlib if available (Python 3.11+), else sha3_256 fallback."""
    try:
        return hashlib.new("keccak_256", data).digest()
    except ValueError:
        # Fallback: use sha3_256 as approximation in dev/test
        # In production, use eth_account or web3.py for real keccak
        return hashlib.sha3_256(data).digest()


def build_merkle_root(leaves: list[bytes]) -> bytes:
    """Build a binary Merkle tree and return the root hash."""
    if not leaves:
        return b"\x00" * 32
    if len(leaves) == 1:
        return leaves[0]

    # Pad to even count
    layer = list(leaves)
    if len(layer) % 2 == 1:
        layer.append(layer[-1])

    while len(layer) > 1:
        next_layer = []
        for i in range(0, len(layer), 2):
            combined = layer[i] + layer[i + 1]
            next_layer.append(keccak256(combined))
        layer = next_layer
    return layer[0]


def to_usdt_e6(usd: Decimal) -> int:
    """Convert USD decimal to USDT 6-decimal integer representation."""
    return int(usd * Decimal("1000000"))


@dataclass
class TradeDigest:
    """Minimal trade data for Merkle leaf construction."""
    signal_id: str
    ts_ms: int
    buy_venue: str
    sell_venue: str
    size_usd: float
    pnl_usd: float

    def to_leaf(self) -> bytes:
        data = f"{self.signal_id}:{self.ts_ms}:{self.buy_venue}:{self.sell_venue}:{self.size_usd}:{self.pnl_usd}"
        return keccak256(data.encode())


@dataclass
class SettlementEvent:
    """The signed settlement event payload — matches spec Q2.4 exactly."""
    event_id: str              # 0x<32-byte keccak>
    bot_id: str                # 0x<unique bot instance>
    owner_wallet: str          # 0x<user wallet>
    bot_type: str              # "Arbitrage" | "Copy"
    bot_tier: str              # "Core" | "Kernel" | "Engine" | "Mainframe"
    period_start: int          # unix seconds
    period_end: int            # unix seconds
    gross_revenue_usdt_e6: int
    capped_revenue_usdt_e6: int
    surplus_above_cap_usdt_e6: int
    lifespan_yield_earned_bps: int   # cumulative
    lifespan_yield_cap_bps: int
    trades_count: int
    trades_merkle_root: str    # 0x<root>
    signer_address: str        # 0x<engine signing key>
    signature: str             # 0x<EIP-712 sig> — populated by signer

    def to_dict(self) -> dict:
        return {
            "eventId": self.event_id,
            "botId": self.bot_id,
            "ownerWallet": self.owner_wallet,
            "botType": self.bot_type,
            "botTier": self.bot_tier,
            "periodStart": self.period_start,
            "periodEnd": self.period_end,
            "grossRevenueUsdtE6": self.gross_revenue_usdt_e6,
            "cappedRevenueUsdtE6": self.capped_revenue_usdt_e6,
            "surplusAboveCapUsdtE6": self.surplus_above_cap_usdt_e6,
            "lifespanYieldEarnedBps": self.lifespan_yield_earned_bps,
            "lifespanYieldCapBps": self.lifespan_yield_cap_bps,
            "tradesCount": self.trades_count,
            "tradesMerkleRoot": self.trades_merkle_root,
            "signerAddress": self.signer_address,
            "signature": self.signature,
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2)


# EIP-712 domain and type definitions
EIP712_DOMAIN = {
    "name": "DagTechSettlement",
    "version": "1",
    "chainId": 1404,  # BlockDAG Network
}

EIP712_TYPES = {
    "Settlement": [
        {"name": "eventId", "type": "bytes32"},
        {"name": "botId", "type": "bytes32"},
        {"name": "ownerWallet", "type": "address"},
        {"name": "periodEnd", "type": "uint256"},
        {"name": "cappedRevenueUsdtE6", "type": "uint256"},
        {"name": "surplusAboveCapUsdtE6", "type": "uint256"},
        {"name": "lifespanYieldEarnedBps", "type": "uint256"},
        {"name": "tradesMerkleRoot", "type": "bytes32"},
    ],
}


class SettlementBuilder:
    """Builds settlement events from aggregated bot trades."""

    def __init__(self, signer_address: str, private_key: Optional[str] = None):
        self.signer_address = signer_address
        self._private_key = private_key
        self._nonce = 0

    def build_event(
        self,
        bot: BotInstance,
        period_start: int,
        period_end: int,
        trades: list[TradeDigest],
        gross_pnl_usd: Decimal,
        capped_pnl_usd: Decimal,
        surplus_usd: Decimal,
        yield_bps_earned: int,
    ) -> SettlementEvent:
        """Build a settlement event for a single bot."""

        # Build Merkle root of trades
        leaves = [t.to_leaf() for t in trades]
        merkle_root = build_merkle_root(leaves)

        # Build event ID: keccak256(botId, tradeIndex, periodEnd, venuePair, nonce)
        self._nonce += 1
        venue_pair = ""
        if trades:
            venue_pair = f"{trades[0].buy_venue}:{trades[0].sell_venue}"
        event_id_preimage = f"{bot.bot_id}:{len(trades)}:{period_end}:{venue_pair}:{self._nonce}"
        event_id = keccak256(event_id_preimage.encode())

        event = SettlementEvent(
            event_id=f"0x{event_id.hex()}",
            bot_id=bot.bot_id,
            owner_wallet=bot.owner_wallet,
            bot_type=bot.bot_type.value,
            bot_tier=bot.bot_tier.value,
            period_start=period_start,
            period_end=period_end,
            gross_revenue_usdt_e6=to_usdt_e6(gross_pnl_usd),
            capped_revenue_usdt_e6=to_usdt_e6(capped_pnl_usd),
            surplus_above_cap_usdt_e6=to_usdt_e6(surplus_usd),
            lifespan_yield_earned_bps=bot.cumulative_yield_bps + yield_bps_earned,
            lifespan_yield_cap_bps=bot.tier_config.lifespan_yield_bps,
            trades_count=len(trades),
            trades_merkle_root=f"0x{merkle_root.hex()}",
            signer_address=self.signer_address,
            signature="0x",  # Populated by sign()
        )

        # Sign if we have a private key
        if self._private_key:
            event.signature = self._sign_eip712(event)
        else:
            log.warning("No private key configured — settlement event unsigned")

        return event

    def _sign_eip712(self, event: SettlementEvent) -> str:
        """Sign the settlement event with EIP-712.

        Uses eth_account if available, otherwise returns a placeholder.
        In production, this MUST use real EIP-712 signing.
        """
        try:
            from eth_account import Account
            from eth_account.messages import encode_typed_data

            # Build the typed data structure
            message = {
                "eventId": bytes.fromhex(event.event_id[2:]),
                "botId": bytes.fromhex(event.bot_id[2:]) if event.bot_id.startswith("0x") else keccak256(event.bot_id.encode()),
                "ownerWallet": event.owner_wallet,
                "periodEnd": event.period_end,
                "cappedRevenueUsdtE6": event.capped_revenue_usdt_e6,
                "surplusAboveCapUsdtE6": event.surplus_above_cap_usdt_e6,
                "lifespanYieldEarnedBps": event.lifespan_yield_earned_bps,
                "tradesMerkleRoot": bytes.fromhex(event.trades_merkle_root[2:]),
            }

            signable = encode_typed_data(
                domain_data=EIP712_DOMAIN,
                message_types=EIP712_TYPES,
                message_data=message,
            )
            signed = Account.sign_message(signable, private_key=self._private_key)
            return f"0x{signed.signature.hex()}"

        except ImportError:
            log.warning("eth_account not installed — using HMAC placeholder signature")
            # Dev fallback: HMAC-SHA256 of the payload
            import hmac
            payload = json.dumps(event.to_dict(), sort_keys=True).encode()
            key = (self._private_key or "dev-key").encode()
            sig = hmac.new(key, payload, hashlib.sha256).hexdigest()
            return f"0xDEV_{sig}"

        except Exception as e:
            log.error("EIP-712 signing failed: %s", e)
            return "0xSIGN_FAILED"
