# How a step-up SIP changes the final amount

A SIP is a fixed amount paid into a fund every month. A step-up SIP raises that amount by a fixed percent each year. This page shows, with plain arithmetic, what that does to the final amount.

All figures assume ₹10,000 a month for 20 years at an assumed 12% a year. They are an illustration from arithmetic, not a forecast and not market data.

## Overview

```embed
{
  "name": "stat-cards",
  "cards": [
    {"label": "Flat SIP", "value": "₹99.9 lakh", "note": "Total invested: ₹24.0 lakh", "tip": "The monthly amount stays at ₹10,000 for all 20 years."},
    {"label": "5% yearly step-up", "value": "₹137.4 lakh", "note": "Total invested: ₹39.7 lakh", "tip": "The monthly amount rises by 5% once every 12 months."},
    {"label": "10% yearly step-up", "value": "₹198.9 lakh", "note": "Total invested: ₹68.7 lakh", "tip": "The monthly amount rises by 10% once every 12 months."}
  ],
  "source": "Arithmetic from the stated inputs",
  "asOf": "Illustration, not market data"
}
```

The gap between the plans is large because the step-up plans put in more money each year.

```embed
{
  "name": "chart",
  "kind": "line",
  "title": "The 10% step-up plan reaches ₹198.9 lakh in year 20, against ₹99.9 lakh for a flat SIP",
  "xLabel": "Year",
  "yLabel": "Final amount (₹ lakh)",
  "unit": " lakh",
  "x": ["Year 5", "Year 10", "Year 15", "Year 20"],
  "series": [
    {"label": "Flat SIP", "values": [8.2, 23.2, 50.5, 99.9]},
    {"label": "5% yearly step-up", "values": [9.0, 27.9, 65.3, 137.4]},
    {"label": "10% yearly step-up", "values": [9.8, 33.7, 86.8, 198.9]}
  ],
  "source": "Arithmetic from the stated inputs",
  "asOf": "Illustration, not market data"
}
```

## How it works

In a flat SIP, the monthly amount never changes. In a step-up SIP, the monthly amount rises once every 12 months by a fixed percent.

The rate of return in this page is the same for all three plans. Only the amount paid in changes.

```embed
{
  "name": "callout",
  "tone": "example",
  "title": "The first two years at a 5% step-up",
  "body": "In year 1 the monthly amount is ₹10,000, so ₹1,20,000 goes in. In year 2 the monthly amount is ₹10,500, so ₹1,26,000 goes in. At a 10% step-up, year 2 is ₹11,000 a month, so ₹1,32,000 goes in."
}
```

```embed
{
  "name": "callout",
  "tone": "definition",
  "title": "Step-up SIP",
  "body": "A SIP where the monthly amount rises by a fixed percent at set intervals, usually once a year."
}
```

## The numbers

Values are in ₹ lakh. One lakh is 1,00,000.

```embed
{
  "name": "data-table",
  "title": "Result after 20 years at an assumed 12% a year",
  "columns": [
    {"key": "plan", "label": "Plan"},
    {"key": "invested", "label": "Total invested (₹ lakh)", "numeric": true, "tip": "The sum of all monthly instalments paid in."},
    {"key": "final", "label": "Final amount (₹ lakh)", "numeric": true, "tip": "The invested money plus the assumed growth."},
    {"key": "gain", "label": "Gain (₹ lakh)", "numeric": true, "tip": "Final amount minus total invested."},
    {"key": "share", "label": "Share of final amount that is your own money (%)", "numeric": true, "tip": "Total invested divided by the final amount."}
  ],
  "rows": [
    {"plan": "Flat SIP", "invested": 24.0, "final": 99.9, "gain": 75.9, "share": 24.0},
    {"plan": "5% yearly step-up", "invested": 39.7, "final": 137.4, "gain": 97.7, "share": 28.9},
    {"plan": "10% yearly step-up", "invested": 68.7, "final": 198.9, "gain": 130.2, "share": 34.6}
  ],
  "source": "Arithmetic from the stated inputs",
  "asOf": "Illustration, not market data"
}
```

```embed
{"name": "callout", "tone": "limits", "title": "The rate is assumed, never promised", "body": "The 12% a year is an assumed rate, not a promise. Real fund returns move up and down and can be negative. These figures do not count inflation or tax."}
```

## Try it

Change the amount, the rate, the years and the step-up in the calculator below.

```embed
{"name":"calculator","slug":"step-up-sip"}
```

## Common questions

```embed
{
  "name": "qa-cards",
  "items": [
    {"q": "What is a step-up SIP?", "a": "A SIP where the monthly amount rises by a fixed percent at set intervals, usually once a year."},
    {"q": "Does the step-up change the return rate?", "a": "No. The rate is the same in every plan on this page. The final amount is larger because more money goes in."},
    {"q": "What happens if a step-up year is skipped?", "a": "The monthly amount stays at the older level for that year. Later years then start from that lower base, so the final amount is lower than in the plan with no skipped year."},
    {"q": "Are these figures a forecast?", "a": "No. They are arithmetic on stated inputs. Real returns differ from year to year."}
  ]
}
```

## Method and sources

Each monthly instalment is paid at the start of the month. It then grows at the monthly rate for every month left, including its own month. The monthly rate is the yearly rate divided by 12. The final amount is the sum of all instalments after growth.

Assumptions used for every figure:

- Starting monthly amount: ₹10,000.
- Period: 20 years (240 months).
- Assumed return: 12% a year, so 1% a month.
- Step-up: once every 12 months, by 5% or 10%.
- No inflation, tax, fees or exit load.

Values are rounded to one decimal place in lakh.

```embed
{
  "name": "callout",
  "tone": "takeaway",
  "title": "Educational use only",
  "body": "This page explains how a calculation works. It is educational and is not investment advice."
}
```
