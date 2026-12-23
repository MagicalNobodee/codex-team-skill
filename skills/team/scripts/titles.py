"""Shared sidebar names for Team leader and members."""
import re

MEMBERS = {
    "gemini-4-helium": ("🟡", "Helium"),
    "gemini-4-neon": ("🟣", "Neon"),
    "gemini-4-carbon": ("🔵", "Carbon"),
    "gemini-4-argon": ("🟢", "Argon"),  # existing members
}
MODELS = frozenset(MEMBERS)

def model_routes(available):
    chain = ("gemini-4-helium", "gemini-4-neon", "gemini-4-carbon")
    return {tier: [m for m in chain[start:] if m in available]
            for start, tier in enumerate(("light", "default", "hard"))}

def title(role, model=None, leader=False):
    if not re.fullmatch(r"[一-鿿A-Za-z0-9]{2,4}", role):
        raise ValueError("请用 2 至 4 个字概括任务，例如 前端开发")
    if leader or model is None:
        return f"👑 总控 · {role}"
    icon, label = MEMBERS[model]
    return f"{icon} Team · {role} ({label})"
