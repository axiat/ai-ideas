"""Editable memory + action-chunk head module for RoboMME VLA autoresearch.

ONLY THIS FILE may be edited by autonomous coding agents during inner-loop search.
`prepare_eval.py` and `readonly_manifest.json` are read-only and SHA-256 verified.

Contract:
    class CandidateMemoryPolicy(nn.Module):
        def __init__(self, d_vis: int = 2048, d_state: int = 8, action_horizon: int = 20, action_dim: int = 8, d_model: int = 256): ...
        def forward(
            self,
            pooled_vis: torch.Tensor,   # (B, T, d_vis) pooled frozen pi0.5 SigLIP tokens
            states: torch.Tensor,       # (B, T, d_state) normalized proprioceptive states
            demo_mask: torch.Tensor,    # (B, T) bool: True during pre-execution video demo / prompt phase
        ) -> torch.Tensor:              # (B, T, action_horizon, action_dim) predicted action chunks
"""

from __future__ import annotations

import math
import torch
import torch.nn as nn
import torch.nn.functional as F


class CandidateMemoryPolicy(nn.Module):
    """Surprise-gated causal episodic memory adapter over frozen pi0.5 features."""

    def __init__(
        self,
        d_vis: int = 2048,
        d_state: int = 8,
        action_horizon: int = 20,
        action_dim: int = 8,
        d_model: int = 256,
        num_slots: int = 8,
    ) -> None:
        super().__init__()
        self.action_horizon = action_horizon
        self.action_dim = action_dim
        self.d_model = d_model
        self.num_slots = num_slots

        self.vis_proj = nn.Sequential(
            nn.LayerNorm(d_vis),
            nn.Linear(d_vis, d_model),
            nn.GELU(),
        )
        self.state_proj = nn.Sequential(
            nn.Linear(d_state, d_model // 2),
            nn.GELU(),
            nn.Linear(d_model // 2, d_model),
        )
        self.phase_emb = nn.Embedding(2, d_model)

        # Causal attention over past demonstration & execution frames with surprise gating
        self.q_proj = nn.Linear(d_model, d_model)
        self.k_proj = nn.Linear(d_model, d_model)
        self.v_proj = nn.Linear(d_model, d_model)
        self.surprise_gate = nn.Sequential(
            nn.Linear(d_model * 2, d_model),
            nn.Sigmoid(),
        )
        self.head = nn.Sequential(
            nn.LayerNorm(d_model * 2),
            nn.Linear(d_model * 2, d_model),
            nn.GELU(),
            nn.Linear(d_model, action_horizon * action_dim),
        )

    def forward(
        self,
        pooled_vis: torch.Tensor,
        states: torch.Tensor,
        demo_mask: torch.Tensor,
    ) -> torch.Tensor:
        bsz, seq_len, _ = pooled_vis.shape
        phase_ids = demo_mask.long().clamp(0, 1)
        h = self.vis_proj(pooled_vis) + self.state_proj(states) + self.phase_emb(phase_ids)

        # Compute temporal novelty / surprise bonus relative to previous step
        prev_h = torch.cat([h[:, :1], h[:, :-1]], dim=1)
        delta = (h - prev_h).norm(dim=-1, keepdim=True)  # (B, T, 1)
        novelty_bias = torch.tanh(delta).squeeze(-1) * 0.5  # (B, T)

        q = self.q_proj(h)
        k = self.k_proj(h)
        v = self.v_proj(h)

        scale = 1.0 / math.sqrt(self.d_model)
        scores = torch.matmul(q, k.transpose(-2, -1)) * scale  # (B, T, T)
        # Boost demonstration frames and high-novelty keyframes
        key_bonus = demo_mask.float() * 0.75 + novelty_bias
        scores = scores + key_bonus.unsqueeze(1)

        causal_mask = torch.triu(
            torch.ones(seq_len, seq_len, device=h.device, dtype=torch.bool),
            diagonal=1,
        )
        scores = scores.masked_fill(causal_mask.unsqueeze(0), float("-inf"))
        attn = F.softmax(scores, dim=-1)
        mem_ctx = torch.matmul(attn, v)

        gate = self.surprise_gate(torch.cat([h, mem_ctx], dim=-1))
        fused = torch.cat([h, gate * mem_ctx], dim=-1)
        out = self.head(fused)
        return out.view(bsz, seq_len, self.action_horizon, self.action_dim)
