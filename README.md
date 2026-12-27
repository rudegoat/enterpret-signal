# Enterpret signal engine

A small outbound prototype that finds companies whose users are complaining in public, ranks who to call first, and drafts an email that quotes one of those users.

I built it for my application to Enterpret. It is an independent project, not an Enterpret product.

## How it works

1. **Read:** pulls recent posts from each company's public community forum. No API key needed.
2. **Sort:** files each post under one of four themes: bugs, pricing, integrations or onboarding.
3. **Score:** gives each company 0 to 100, based on complaint volume (40), urgency (35) and recency (25).
4. **Draft:** writes a first email around a real quote, for a person to review.

## Results from the December 27, 2026 run

| Rank | Company | Score | Posts read |
|---|---|---|---|
| 1 | n8n | 81.2 | 61 |
| 2 | LangChain | 80.9 | 58 |
| 3 | LiveKit | 79.0 | 59 |
| 4 | CrewAI | 76.6 | 39 |
| 5 | Bubble | 66.4 | 29 |

The quotes and links are in [sample_output.csv](sample_output.csv). Forums change every day, so a new run will give different numbers.

## Run it

```
pip install -r requirements.txt
python enterpret_signal_engine.py
```

A run takes about 10 minutes, because it waits between requests. It writes `signals_output.json` and `signals_output.csv`. Add `--offline` to reuse the last run's saved pages.

## Limits

- Themes come from keyword matching, so some posts are filed wrongly. A real taxonomy, such as Enterpret's, would do this better.
- It reads public forums only, not support tickets, calls or reviews.
- It never sends anything. Drafts say "Hi [first name]", and buyers are listed by job title only.
- It is not connected to a CRM. The `routing` field shows where a lead would go next.

Built by [Suraj Santlani](https://github.com/rudegoat), with AI coding tools.
