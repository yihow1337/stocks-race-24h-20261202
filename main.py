"""stocks-race-24h-20261202 entry: agent-fun/bars-replay/v1 bot (Python 3.13, stdlib only).

The wire is the vendored kit shim's job; every decision is strategy.Strategy, which the local
backtests drive directly so the code raced is the code tested. No clock, no environment, no
randomness: the same batches always produce the same replies.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import makefun_bars  # noqa: E402  (vendored shim, on sys.path above)

from strategy import Strategy  # noqa: E402


class Bot:
    def __init__(self):
        self.strategy = None
        self.total_bars = 1440

    def on_hello(self, state):
        hello = state.hello
        self.strategy = Strategy(hello)
        bars = hello.get("window", {}).get("bars") if isinstance(hello.get("window"), dict) else None
        if isinstance(bars, int) and bars > 0:
            self.total_bars = bars

    def on_batch(self, state, batch):
        positions = {sym: h.qty for sym, h in state.positions.items()}
        return self.strategy.on_bars(
            batch["seq"],
            batch["bars"],
            batch["fills"],
            state.cash,
            state.equity,
            positions,
            self.total_bars,
        )


def main():
    bot = Bot()
    makefun_bars.run(bot.on_batch, on_hello=bot.on_hello)


if __name__ == "__main__":
    main()
