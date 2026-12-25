# AlphaSift track record

Every trading day after the close, a GitHub Action runs each built-in strategy with `--no-llm --save-run` and commits the saved run here. Picks are never edited afterwards; the git history is the timestamped record. Each pick is then measured at T+5 / T+10 / T+20 trading days against its market benchmark.

**Dashboard:** https://gl-quant.pages.dev/ · Code: [xuy132/GL-Quant](https://github.com/xuy132/GL-Quant) · Updated 2026-12-25T02:41:37+00:00 · 704 saved runs

> For research only, not investment advice. From 2026-11-21, entry uses `next_open` (explicitly tracking one-price limit-up untradable blocks); legacy pre-switch runs used signal-day `close`. Returns deduct round-trip costs, ignore dividends, and small samples are noisy.

## Scorecard (T+5 / T+20)

| Market | Strategy | Runs | T+5 n | T+5 excess | T+5 beat | T+20 n | T+20 excess | T+20 beat |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| cn | 均衡多因子 [AI] | 20 | 90 | +2.00% | 59% | 15 | +6.10% | 93% |
| cn | 均衡多因子 | 30 | 135 | +1.61% | 57% | 60 | +1.36% | 57% |
| cn | 蓝筹收益质量 [AI] | 20 | 90 | -0.37% | 48% | 15 | -1.18% | 47% |
| cn | 蓝筹收益质量 | 30 | 135 | +0.02% | 54% | 60 | -0.63% | 42% |
| cn | 资金热度 [AI] | 21 | 95 | +0.52% | 51% | 20 | +0.81% | 55% |
| cn | 资金热度 | 30 | 135 | -0.79% | 47% | 59 | +3.76% | 61% |
| cn | 双低选股 [AI] | 20 | 90 | +1.95% | 73% | 15 | +12.33% | 80% |
| cn | 双低选股 | 30 | 135 | +1.45% | 67% | 60 | +4.21% | 70% |
| cn | 低波质量 [AI] | 21 | 95 | +0.68% | 61% | 20 | +2.14% | 65% |
| cn | 低波质量 | 30 | 135 | +1.01% | 62% | 60 | -0.53% | 42% |
| cn | 趋势质量 [AI] | 21 | 95 | +0.64% | 48% | 20 | +3.08% | 55% |
| cn | 趋势质量 | 30 | 135 | +0.74% | 56% | 60 | +1.05% | 47% |
| cn | 超跌反转 [AI] | 20 | 90 | +2.18% | 66% | 15 | +14.94% | 87% |
| cn | 超跌反转 | 30 | 135 | +0.06% | 49% | 60 | +3.60% | 58% |
| cn | 稳健价值 [AI] | 21 | 95 | +1.08% | 57% | 20 | +3.41% | 75% |
| cn | 稳健价值 | 30 | 135 | +1.40% | 61% | 60 | +0.87% | 55% |
| cn | 缩量回踩 [AI] | 20 | 90 | +0.30% | 57% | 15 | +1.35% | 60% |
| cn | 缩量回踩 | 30 | 134 | +0.19% | 55% | 59 | -0.06% | 53% |
| cn | 放量突破 [AI] | 14 | 41 | +0.13% | 41% | 0 | – | – |
| cn | 放量突破 | 30 | 67 | -1.75% | 37% | 26 | +2.18% | 46% |
| hk | 全球低估值 | 30 | 130 | +0.84% | 60% | 55 | +1.56% | 60% |
| in | 全球低估值 | 29 | 125 | -0.79% | 38% | 50 | -2.89% | 18% |
| jp | 全球低估值 | 29 | 125 | -0.18% | 45% | 50 | -1.27% | 44% |
| kr | 全球低估值 | 30 | 130 | +1.07% | 57% | 55 | +6.53% | 73% |
| tw | 全球低估值 | 30 | 130 | +0.46% | 53% | 55 | +1.87% | 62% |
| us | 全球低估值 | 29 | 130 | +0.30% | 48% | 55 | -0.91% | 47% |
| us | US Momentum Quality | 29 | 130 | -0.35% | 49% | 55 | -0.66% | 40% |

## Same-day risk control (CN, T+5)

Rules plus pre-model red flags use the original candidate pool. Only settled three-way next-open dates enter the means. Deltas appear after ten dates and do not establish statistical significance.

| Strategy | Paired / recorded | Rules | Rules + flags | AI | Flags − rules (pp) | AI − flags (pp) |
|---|---:|---:|---:|---:|---:|---:|
| balanced_alpha | 2 / 6 | +2.13% | +3.71% | +0.28% | – | – |
| blue_chip_income | 1 / 6 | +3.81% | +3.81% | +3.81% | – | – |
| capital_heat | 1 / 6 | -3.52% | -3.52% | -2.65% | – | – |
| dual_low | 1 / 6 | -0.10% | -0.10% | -0.25% | – | – |
| low_volatility_quality | 1 / 6 | -3.83% | -3.83% | -3.28% | – | – |
| momentum_quality | 3 / 6 | +1.51% | +0.15% | +0.49% | – | – |
| oversold_reversal | 4 / 6 | +0.42% | +0.42% | +0.81% | – | – |
| quality_value | 1 / 6 | +0.37% | +0.37% | -1.15% | – | – |
| shrink_pullback | 1 / 6 | -4.55% | -4.55% | -4.75% | – | – |
| volume_breakout | 3 / 6 | -2.17% | -2.01% | -2.01% | – | – |

## Latest session

- **asia** finished 2026-12-24T17:23:54+00:00: 0/0 strategies ok (15 skipped)
- **us** finished 2026-12-25T02:41:10+00:00: 2/2 strategies ok

Raw runs: [`data/runs/`](data/runs) · derived site data: [`site/`](site)
