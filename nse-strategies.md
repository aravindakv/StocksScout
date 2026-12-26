# NSE stock-screening strategies: your 13 plus 15 more

Checked on 26 December 2026. For delivery (cash) equity, long only.

This is research material, not investment advice. I am not a SEBI-registered adviser. Past and back-tested returns do not predict future ones.

**How to read it**

- **Strategies 1–13** are yours, shortened but with the rules unchanged.
- **Strategies 14–28** are new.
- **Evidence grades** apply to the idea, not to the exact default numbers:
  - **A**: supported by Indian studies or a long NSE index history
  - **B**: some Indian evidence, but mixed, weaker or from a single source
  - **C**: popular with traders; I found no solid Indian study in this search
  - **–**: not graded, because I did not look for evidence on it
- **Defaults** in 14–28 are starting points I chose, unless a source is named. Test them before using them.

---

## 1. Main findings

1. **All 13 of your strategies use only price and volume.** None looks at the business. The most useful additions are therefore fundamental ones: F-score (14), earnings surprise (15) and value (16).
2. **None of the 13 says when to sell.** Each new strategy below has an exit rule. Yours need one too before you back-test them.
3. **Momentum has trailed the market recently.** Nifty200 Momentum 30 beat its parent over 20 years, but was behind it over the last 1, 3 and 5 years. Value led by a wide margin over 3 and 5 years.

### Total returns to 30 November 2026 (3 and 5 years are per year)

| Index | 1 year | 3 years | 5 years | 1-year volatility |
|---|---:|---:|---:|---:|
| Nifty 50 | 0.82% | 10.36% | 10.29% | 14.88% |
| Nifty 200 | 2.34% | 11.84% | 11.51% | 15.16% |
| Nifty 500 | 2.81% | 11.72% | 11.84% | 15.16% |
| Nifty200 Value 30 | 8.24% | 20.11% | 25.82% | 17.58% |
| Nifty500 Value 50 | 7.13% | 18.23% | 24.17% | 16.77% |
| Nifty200 Alpha 30 | 4.94% | 13.27% | 14.91% | 20.24% |
| Nifty500 Multifactor MQVLv 50 | -2.95% | 10.16% | 14.38% | 15.01% |
| Nifty500 Momentum 50 | 1.84% | 10.56% | 12.42% | 19.86% |
| Nifty100 Low Volatility 30 | 1.01% | 11.02% | 11.66% | 13.29% |
| Nifty200 Momentum 30 | -3.26% | 8.06% | 10.09% | 19.86% |
| Nifty200 Quality 30 | -3.42% | 7.36% | 8.73% | 14.57% |

Source: [NSE Indices dashboard, November 2026][nse-dash]. Index returns leave out your trading costs and tax. Leadership rotates, so the best row here is not a forecast.

---

## 2. All 28 at a glance

| # | Strategy | Type | Data needed | Typical hold | Evidence |
|---:|---|---|---|---|:---:|
| 1 | Below the 200-day average and the all-time high | Weak, may recover | Price | – | – |
| 2 | Reclaimed the 200-day average | Weak, may recover | Price, volume | – | – |
| 3 | 12-1 momentum | Trend | Price | Months | A |
| 4 | Golden cross | Trend | Price | – | – |
| 5 | Calm uptrend | Trend | Price | Months | B |
| 6 | Bullish MACD cross | Trend | Price | – | – |
| 7 | Near the 52-week high on volume | Breakout | Price, volume | – | B |
| 8 | 20-day channel breakout | Breakout | Price | – | – |
| 9 | Volume surge on an up day | Breakout | Price, volume | – | – |
| 10 | Pullback in an uptrend | Dip | Price | – | – |
| 11 | Stretched below the 20-day average | Dip | Price | – | – |
| 12 | Bollinger squeeze | Quiet | Price | – | – |
| 13 | Quiet accumulation | Quiet | Price, volume | – | – |
| **14** | **Piotroski F-score** | Fundamental | Annual accounts | 12 months | **A** |
| **15** | **Earnings surprise drift** | Fundamental | Quarterly EPS, result dates | About 3 months | **B** |
| **16** | **Value composite** | Fundamental | P/E, P/B, P/S, yield | 6–12 months | **A** |
| **17** | **Volatility-adjusted momentum** | Trend | Price | 6 months | **A** |
| **18** | **52-week-high ranking** | Trend | Price | 3–6 months | **B** |
| **19** | **Relative plus absolute momentum** | Trend | Price | 1–6 months | **B** |
| **20** | **Magic Formula** | Fundamental | Annual accounts | 12 months | **B** |
| **21** | **Multi-factor score** | Fundamental + price | Both | 6 months | **B** |
| **22** | **Promoter and insider buying** | Event | SEBI disclosures | 6–12 months | **B** |
| **23** | **Nifty 200-day market filter** | Portfolio switch | Nifty price | Weeks to years | **B** |
| **24** | **Dual momentum: Nifty, gold, debt** | Portfolio switch | ETF or fund prices | Months | **B** |
| **25** | **Supertrend flip** | Trend | Price | Weeks | **C** |
| **26** | **Trend template with VCP** | Breakout | Price, volume | Weeks to months | **C** |
| **27** | **NR7 range contraction** | Quiet | Price | Days | **C** |
| **28** | **Delivery-volume spike** | Quiet | NSE delivery data | Weeks | **C** |

---

## 3. Your 13 strategies

**Filter before any strategy runs:** leave out stocks that trade less than ₹5 crore a day on average, or that have less than a year of prices.

### Weak now, perhaps recovering

#### 1. Below the 200-day average and the all-time high
- **Rules:** closed below the 200-day average for at least 20 sessions in a row; 20% to 60% under the all-time high.
- **Sort:** closest to the high first.
- **Why it can work:** finds stocks that fell out of favour but did not collapse.
- **When it fails:** most are there for a reason. Cheap against the past is not cheap against the business.
- **Goes with:** 12 or 9. From the new list: **14 (F-score)**, which directly tests whether the business is improving.
- **File:** `plugins/strategies/below_200dma_and_ath.py`

#### 2. Reclaimed the 200-day average
- **Rules:** closed at or above the 200-day average for 1 to 5 sessions, and below it before; volume at least 1.0 times its 20-day average.
- **Sort:** highest volume first.
- **Why it can work:** many large investors watch this average, so a return above it can end a decline.
- **When it fails:** in a sideways market most crosses fail.
- **Goes with:** 9 or 6.
- **File:** `plugins/strategies/reclaim_200dma.py`

### Trends that are already running

#### 3. 12-1 momentum
- **Rules:** return from 12 months ago to 1 month ago is in the top 20% of eligible stocks, and above 0%.
- **Sort:** highest return first.
- **Why it can work:** past winners have often kept winning for some months.
- **When it fails:** sharp crashes when the market turns.
- **Goes with:** 5 or 10. From the new list: **23 (market filter)**.
- **Evidence found:** a University of Delhi study supports momentum profits in India and finds they come from the winners rather than from shorting losers, which suits a long-only investor ([study][maheshwari]). For the recent weak years, see section 1.
- **File:** `plugins/strategies/momentum_12_1.py`

#### 4. Golden cross
- **Rules:** the 50-day average crossed above the 200-day average within the last 20 sessions and is still above it; close above the 50-day average.
- **Sort:** most recent cross first.
- **Why it can work:** the medium-term trend has overtaken the long-term one.
- **When it fails:** averages lag, so much of the move may be over.
- **Goes with:** 6 or 13.
- **File:** `plugins/strategies/golden_cross.py`

#### 5. Calm uptrend
- **Rules:** 63-session volatility among the lowest 30% of eligible stocks; close above the 200-day average; that average is higher than 20 sessions ago.
- **Sort:** calmest first.
- **Why it can work:** calm stocks have often done better for their risk than theory suggests, and are easier to hold.
- **When it fails:** lags badly in strong rallies; calm can end without warning.
- **Goes with:** 3.
- **Evidence found:** over 5 years Nifty100 Low Volatility 30 returned 11.66% a year against 10.29% for the Nifty 50, with lower volatility. That is a helpful result, but only one period.
- **File:** `plugins/strategies/low_volatility_trend.py`

#### 6. Bullish MACD cross
- **Rules:** MACD (12, 26) crossed above its signal line (9) within the last 3 sessions and is still above it; close above the 50-day average.
- **Sort:** most recent cross first.
- **Why it can work:** the move is speeding up.
- **When it fails:** many signals, and a large share are noise.
- **Goes with:** any slower trend rule. Weak alone.
- **File:** `plugins/strategies/macd_cross.py`

### Breakouts

#### 7. Near the 52-week high on volume
- **Rules:** at most 3% under the 52-week high; volume at least 1.5 times its 20-day average.
- **Sort:** highest volume first.
- **Why it can work:** few holders are waiting to get out at break-even.
- **When it fails:** false breakouts are common, and there is little room for a stop.
- **Goes with:** 8 and 9.
- **Evidence found:** the research supports *ranking* by closeness to the high (see 18), not this one-day volume trigger.
- **File:** `plugins/strategies/breakout_52w_high.py`

#### 8. 20-day channel breakout
- **Rules:** close above the highest high of the previous 20 sessions; close above the 200-day average; average daily range at most 6% of the price.
- **Sort:** highest one-month return first.
- **Why it can work:** a classic trend-following rule: buy strength.
- **When it fails:** wins on a few large trends and loses often in between.
- **Goes with:** 7 or 3.
- **File:** `plugins/strategies/donchian_breakout.py`

#### 9. Volume surge on an up day
- **Rules:** volume at least 2.5 times its 20-day average; price up at least 2% on the day.
- **Sort:** highest volume first.
- **Why it can work:** something changed the market's mind, and news is not always fully priced in on day one.
- **When it fails:** a one-off block deal, or news already in the price.
- **Goes with:** any breakout, or 2. From the new list: **15 (earnings surprise)**.
- **File:** `plugins/strategies/volume_surge.py`

### Dips in an uptrend

#### 10. Pullback in an uptrend
- **Rules:** RSI (14) at or below 40; close above the 200-day average; that average is higher than 20 sessions ago.
- **Sort:** lowest RSI first.
- **Why it can work:** a low RSI in a rising stock is a pause, if the trend holds.
- **When it fails:** every downtrend starts as a dip in an uptrend.
- **Goes with:** 3. Avoid pairing with 11, since they largely find the same stocks.
- **File:** `plugins/strategies/rsi_pullback.py`

#### 11. Stretched below the 20-day average
- **Rules:** at least 2 standard deviations below the 20-day average; close above the 200-day average.
- **Sort:** most stretched first.
- **Why it can work:** sharp drops in healthy stocks are often partly undone within days.
- **When it fails:** a stock can stay stretched, and a real change in the business looks the same at first.
- **Goes with:** 3 or 5.
- **File:** `plugins/strategies/mean_reversion.py`

### Quiet before a move

#### 12. Bollinger squeeze
- **Rules:** Bollinger bands (20, 2) within the narrowest 10% of the last 126 sessions.
- **Sort:** narrowest first.
- **Why it can work:** quiet and wild periods alternate.
- **When it fails:** says nothing about direction.
- **Goes with:** a rule that gives direction, such as 5 or 3.
- **File:** `plugins/strategies/bollinger_squeeze.py`

#### 13. Quiet accumulation
- **Rules:** close above the 200-day average; volume at least 1.2 times its 20-day average; price changed by at most 1% on the day.
- **Sort:** highest volume first.
- **Why it can work:** someone may be buying patiently.
- **When it fails:** rising volume can also mean large holders are selling.
- **Goes with:** 5 or 7. From the new list: **28 (delivery spike)**.
- **File:** `plugins/strategies/quiet_accumulation.yaml`

---

## 4. New strategies

File names are suggestions that match your folder.

### Fundamental strategies (the biggest gap in your list)

#### 14. Piotroski F-score, evidence A
Nine yes/no checks on whether a company's finances are improving.

- **Rules:** F-score of 7 or more. One point for each:
  1. return on assets above 0
  2. operating cash flow above 0
  3. return on assets higher than last year
  4. operating cash flow higher than net profit
  5. long-term debt to assets lower than last year
  6. current ratio higher than last year
  7. no new shares issued in the year
  8. gross margin higher than last year
  9. asset turnover higher than last year
- **Leave out:** banks, NBFCs and insurers. The ratios do not suit them.
- **Sort:** highest score first, then lowest price-to-book.
- **Exit:** re-score after each annual result; sell below 5.
- **Why it can work:** the market is slow to react to improving accounts.
- **When it fails:** it uses old numbers, and accounts can be managed. US evidence has weakened since 2000 ([Cardiff thesis][cardiff]).
- **Evidence:**
  - Of four quality measures tested on NSE non-financial firms from 2002 to 2025, only the F-score clearly separated good firms from bad. Its top group returned 27.30% a year against 16.46% for the Nifty 500, **before costs** and with equal weights, which favours small companies ([study][epalli]).
  - An ISB thesis covering 2013–2022 links each extra point to about 3.7% more market-adjusted return over the next year ([thesis][isb]).
- **Goes with:** 1, 3 or 16.
- **File:** `piotroski_f_score.py`

#### 15. Earnings surprise drift, evidence B
Prices can keep moving in the direction of a surprise for weeks after results.

- **Rules:**
  - surprise = (EPS this quarter − EPS same quarter last year) ÷ share price about a week before the result
  - surprise in the top 10% of eligible stocks
  - buy from day 2 after the announcement, not on the day
- **Sort:** largest surprise first.
- **Exit:** after about 60 sessions, or just before the next result.
- **Why it can work:** investors under-react to earnings news.
- **When it fails:** one-off gains inflate EPS. Use profit before exceptional items where you can.
- **Evidence, which conflicts:**
  - For: over 2002–2017, the highest-surprise Nifty 500 stocks beat the lowest by about 6% between day 2 and day 64 ([study][pead]). A long-only investor captures only part of that gap.
  - Against: a [large-cap study][pead-large] and a [Nottingham dissertation][pead-nott] found drift mainly after *bad* news. So it may work better as a reason to **avoid or sell** after a poor result.
- **Data:** you need the actual announcement date, not only the quarter-end.
- **Goes with:** 9 or 7.
- **File:** `earnings_drift.py`

#### 16. Value composite, evidence A
Cheap on several measures at once, so that one distorted ratio does not decide.

- **Rules:** average the percentile ranks of earnings yield (E/P), book-to-price (B/P), sales-to-price (S/P) and dividend yield; keep the cheapest 20%. Net profit must be above 0. (My version, not NSE's exact formula.)
- **Sort:** cheapest first.
- **Exit:** rebalance every 6–12 months; sell when out of the cheapest 40%.
- **Why it can work:** investors overpay for exciting companies and neglect dull ones.
- **When it fails:** value traps, and years of lagging. It can also crowd into one or two sectors, so cap each sector at about 25%.
- **Evidence:** Nifty200 Value 30 returned 25.82% a year over 5 years against 11.51% for the Nifty 200 ([dashboard][nse-dash]). After a run that strong, do not expect the same again.
- **Goes with:** **14**, the classic pairing, to screen out traps; or 3.
- **File:** `value_composite.py`

#### 20. Magic Formula, evidence B
Greenblatt's mix of cheap and good.

- **Rules:** rank by EBIT ÷ enterprise value, and by EBIT ÷ (net working capital + net fixed assets); add the two ranks. Leave out financials and utilities.
- **Sort:** lowest combined rank; hold 20–30 stocks.
- **Exit:** replace once a year.
- **Why it can work:** combines value and quality in one simple rule.
- **When it fails:** can trail for years. One Indian practitioner's live record did well over 7 years but was behind large caps across years 2–5 ([account][mf-live]).
- **Evidence, which conflicts:** one paper on Nifty 100 stocks for 2007–2024 reports about 1.7 times the benchmark's return ([paper][mf-for]). The broader 2002–2025 study found almost no gap between its best and worst groups ([study][epalli]). I would build 14 and 16 first.
- **File:** `magic_formula.py`

#### 21. Multi-factor score, evidence B
One score from momentum, quality, value and low volatility.

- **Rules:** percentile rank for each of the four; average them; keep the top 10%.
- **Sort:** highest score first.
- **Exit:** rebalance every 6 months.
- **Why it can work:** the four rarely fail together, so the ride is smoother.
- **When it fails:** never the best performer, and hard to explain when it lags.
- **Evidence:** Nifty500 Multifactor MQVLv 50 returned 14.38% a year over 5 years against 11.84% for the Nifty 500, but was behind over 1 and 3 years ([dashboard][nse-dash]).
- **File:** `multi_factor.py`

### Better versions of momentum

17, 18, 19 and your 3 overlap heavily. **Choose one**, or you hold the same stocks four times.

#### 17. Volatility-adjusted momentum, evidence A
The idea behind NSE's own momentum indices.

- **Rules:** divide the 6-month return and the 12-month return by the stock's one-year volatility; standardise both; average them; keep the top 30 of the Nifty 200 or the top 50 of the Nifty 500. (Skipping the latest month, as in your 3, is common. Check NSE's methodology document for the exact formula.)
- **Sort:** highest score first.
- **Exit:** NSE rebalances every 6 months.
- **Why it can work:** prefers steady climbers to stocks that jumped once.
- **When it fails:** still crashes. Maximum drawdown was 67.7% against 63.7% for the Nifty 200.
- **Evidence:** 19.19% a year from April 2005 to February 2026 against 15.08% for the Nifty 200 ([NSE whitepaper][nse-mom]). It has trailed over the last 5 years.
- **Worth copying for every strategy:** NSE also drops stocks with promoter pledges above 20%, and non-F&O stocks that hit their circuit limit on 20% or more of trading days.
- **Goes with:** 23.
- **File:** `vol_adjusted_momentum.py`

#### 18. 52-week-high ranking, evidence B
Your 7 is a one-day trigger. This is a slower ranking.

- **Rules:** close ÷ 52-week high; keep the top 20%. No volume condition.
- **Sort:** highest ratio first.
- **Exit:** rebalance monthly or quarterly; sell when out of the top 40%.
- **Why it can work:** investors hesitate to pay more than a recent high, so good news is priced in slowly.
- **When it fails:** in sharp rebounds, when beaten-down stocks lead.
- **Evidence:** Indian research for October 2004 to August 2023 found better returns and Sharpe ratios nearer the high ([summary][5paisa]), and steadier results than ordinary momentum ([paper][high52]). A small student project found no effect over 30 days ([project][pau]), which is one more reason to hold for months.
- **File:** `high_52w_rank.py`

#### 19. Relative plus absolute momentum, evidence B
The stock must beat other stocks **and** be rising itself.

- **Rules:** 12-1 return in the top 20%; and the same return above what a liquid fund or T-bill paid. Your 3 already asks for "above 0%", so this is a small change: raise that bar to about 6–7%.
- **Sort:** highest return first.
- **Exit:** sell when either condition fails at the monthly check. Hold cash if too few stocks qualify.
- **Why it can work:** moves you to cash in bad markets, when plain momentum still buys the "least bad" stocks.
- **When it fails:** slow to return after a fast rebound.
- **Evidence:** a 2024 study of NSE-listed companies tested six momentum versions and found that combining the two beat conventional momentum ([Sehgal, Pandey and Sen][sehgal]). I could read only the abstract.
- **File:** `combined_momentum.py`, or a setting in `momentum_12_1.py`

### Event strategy

#### 22. Promoter and insider buying, evidence B
- **Rules:** net open-market purchases by promoters or directors over the last 90 days are above 0, by at least 2 people or at least 0.25% of the company. Ignore ESOPs, gifts, preferential allotments and transfers within the promoter group.
- **Sort:** largest purchase against market value first.
- **Exit:** after 6–12 months, or when insiders turn net sellers.
- **Why it can work:** they know the business best and are using their own money.
- **When it fails:** promoters also buy to keep control or to signal confidence.
- **Evidence:** a study of disclosures from 2006 to 2014 found a positive link between net insider buying and later returns ([NSE-NYU paper][insider]). The period is old, and the rules have changed since.
- **Data:** insider-trading (PIT) disclosures on the NSE and BSE websites.
- **Goes with:** 1 or 14.
- **File:** `insider_buying.py`

### Portfolio switches (not stock pickers)

These decide **how much** to invest. Build them as a layer above all the strategies.

#### 23. Nifty 200-day market filter, evidence B
- **Rules:** new buys only when the Nifty 50 or Nifty 500 closes above its 200-day average. Below it: no new buys, or half-size positions.
- **To cut false signals:** check weekly, or need a close 1–2% beyond the average.
- **Why it can work:** the worst falls mostly happen below this average.
- **When it fails:** repeated small losses in sideways markets.
- **Evidence, which conflicts on return:**
  - From 2004, one test had 14.26% a year against 12.68% for holding the Nifty, and cut the largest fall from 58% to 29% ([test][ff-200]).
  - Another, over 22 years, found no gain: 13.4% against 13.5% ([test][mw-200]).
  - Treat it as a way to **reduce the size of falls**, not to earn more.
- **Tax:** each full exit within a year is taxed at the short-term rate. Pausing new buys costs nothing.
- **Goes with:** 3, 17, 18 and all breakouts.
- **File:** `market_regime.py`

#### 24. Dual momentum: Nifty, gold, debt, evidence B
- **Rules:** once a month, compare 12-month returns. If the Nifty 50 has not beaten debt, hold a debt fund. Otherwise hold the Nifty or gold, whichever did better.
- **Why it can work:** gold and Indian shares often move differently.
- **When it fails:** being fully in one asset is uncomfortable, and switches can be late.
- **Evidence:** 14.0% a year against 12.4% for the Nifty 50 from December 1996 to January 2024. In 2008 it fell about 21% while the Nifty fell more than 50% ([test][dual]). The author does not say whether costs and tax are included.
- **Best use:** a simple separate portfolio of 2–3 ETFs, as a yardstick for the stock picker.
- **File:** `dual_momentum.py`

### Popular with traders, weaker evidence

#### 25. Supertrend flip, evidence C
- **Rules:** Supertrend (ATR 10, multiplier 3) turned from down to up within the last 3 sessions; close above the 200-day average.
- **Sort:** most recent flip first.
- **Exit:** when it flips back down. It doubles as a **trailing stop** for any strategy here, which may be its best use.
- **When it fails:** sideways markets.
- **Evidence:** a broker-blog test on Nifty 500 stocks for 2012–2025 found only 40–43% of trades won at every setting, so results depend on a few large winners ([test][supertrend]). I could not confirm how it treated costs or delisted stocks.
- **File:** `supertrend_flip.py`

#### 26. Trend template with VCP, evidence C
Mark Minervini's checklist, then a price range that keeps tightening.

- **Rules:**
  - close above the 50-, 150- and 200-day averages
  - 50-day above 150-day above 200-day
  - 200-day average higher than 20 sessions ago
  - at least 30% above the 52-week low and within 25% of the 52-week high
  - 12-month return better than 70% of stocks
  - then: each of the last 2–3 pullbacks smaller than the one before, on falling volume
- **Entry:** close above the last small high, on volume at least 1.5 times average.
- **Exit:** 7–8% below entry, or a close below the 50-day average.
- **When it fails:** weak markets. The VCP part is hard to code objectively, so start with the template alone.
- **Ready-made code:** PKScreener has a VCP scan.
- **File:** `trend_template.py`

#### 27. NR7 range contraction, evidence C
- **Rules:** today's high-low range is the narrowest of the last 7 sessions; close above the 50- and 200-day averages.
- **Entry:** a move above today's high in the next 1–2 sessions.
- **Exit:** a close below today's low, or after 5–10 sessions.
- **When it fails:** often. It is a timing tool; like your 12, it gives no direction.
- **Cost warning:** short holds mean many trades. See section 6.
- **Ready-made code:** PKScreener has NR4/NR7 scans.
- **File:** `nr7.py`

#### 28. Delivery-volume spike, evidence C
NSE publishes how many shares were actually delivered rather than traded intraday. Your 13 can improve with it.

- **Rules:** delivered quantity at least 2 times its 20-day average; delivery share at least 50% of traded volume; close not down on the day; close above the 200-day average.
- **Sort:** highest delivery multiple first.
- **Exit:** close below the 50-day average.
- **Why it can work:** separates buyers who keep shares from day traders.
- **When it fails:** every delivered share also had a seller, and block deals and index changes distort it.
- **File:** `delivery_spike.py`

---

## 5. What to build first, and how to combine

**Suggested order:** 23 → 17 → 14 → 16 → 15. The first two need only prices. The next two need annual accounts. The last also needs result dates.

| Aim | Combination | Why |
|---|---|---|
| Steady core | 16 + 14 | Cheap, and the business is improving |
| Trend core | 17 + 5, with 23 on top | Strong, not wild, and paused in bad markets |
| Recovery | 1 → 14 → 2 | Fallen, financially sound, then turning up |
| News-driven | 15 + 9 | Good result, confirmed by heavy buying |
| Better entry price | 3 + 10 | Strong stock, bought on a dip |

**Avoid pairing:** 3, 17, 18 and 19 with each other; 10 with 11; 12 with 27.

**Combine by average rank, not by strict AND.** Requiring four rules at once often leaves no stocks.

### Traps when back-testing

- **Survivorship:** testing today's Nifty 500 list on old prices hides the failures. Use the list as it was at the time.
- **Look-ahead:** March accounts are not known on 31 March. Use the announcement date.
- **Corporate actions:** adjust for splits and bonuses, or a 1:1 bonus looks like a 50% crash.
- **Over-tuning:** set the numbers on one period, then test once on another.
- **Entry price:** a signal at the close can only be bought the next day.

---

## 6. Costs, tax and rules in India (FY 2026-27)

These are national rules. Nothing here differs for Bengaluru.

| Item | Rate or rule |
|---|---|
| STT on delivery | 0.1% on the buy and 0.1% on the sale, even on a loss ([source][stt]) |
| Shares held 12 months or less | 20% of the gain, plus cess ([source][tax]) |
| Shares held over 12 months | 12.5% on gains above ₹1.25 lakh a year ([source][tax]) |
| Also payable | Stamp duty, exchange and depository charges, and slippage |

**Why turnover matters:** replacing the whole portfolio every month is 12 round trips, or 2.4% a year in STT alone. Every 6 months it is 0.4%. Short-term tax comes on top. This favours 14, 16, 17 and 20 over 6, 25 and 27.

### If your program places orders through the Kite API

- **A static IP is required** for all API order placement since 1 April 2026 ([Zerodha][z-static]). An ordinary home connection usually has a changing address, so ask your internet provider for a static one.
- **No strategy registration** is needed up to 10 orders a second per exchange and segment ([Zerodha][z-algo]).
- **New since 20 November 2026:** NSE allows static IP access only for investors who code their own algorithms, and brokers must collect a signed undertaking first ([Angel One][nse-nov], [Finnovate][finnovate]).

Confirm the current steps with Zerodha, and tax with a chartered accountant.

---

## 7. Ready-made scripts

| Project | Useful for |
|---|---|
| [PKScreener][pkscreener] | Open-source Python screener for NSE, runs in Docker. Has scans for VCP, NR4/NR7, 52-week highs, MACD, RSI, ATR trailing stops and volume, plus a quick back-test. Good for checking your results against. |
| [OpenAlgo Supertrend back-test][openalgo] | Worked Python example of strategy 25 on SBIN daily data, including costs and position sizing. |

I did not run or security-review either one. Check the licence before copying code, and do not give either one your Kite credentials until you have read it.

---

## 8. Left out on purpose

- **Quality alone** (high ROE, low debt): Nifty200 Quality 30 trailed over 1, 3 and 5 years, and the long study favours the F-score.
- **Futures, options and intraday:** a different risk level, and STT on futures and options rose in April 2026 ([source][stt]).
- **Pairs trading and other short selling:** shares cannot be held short overnight in the cash market.
- **Candlestick patterns:** subjective to code, and I did not look for evidence.

---

## 9. Limits of this research

- I read NSE's dashboard and whitepaper, the earnings-drift study and the four-measure quality study in more detail. For most other papers I saw only the abstract or a search extract.
- I did not back-test anything. The evidence grades are my judgement.
- NSE index history before each index's launch date is back-calculated, which tends to flatter it.
- Blog tests (18's summary, 23, 24, 25) are weaker than academic studies.

[nse-dash]: https://www.niftyindices.com/Index_Dashboard/Index_Dashboard_NOV2026.pdf
[nse-mom]: https://www.niftyindices.com/docs/default-source/indices/nifty200-momentum-30/momentum-strategy-whitepaper_2026.pdf
[maheshwari]: https://emerald.com/insight/content/doi/10.1108/JAMR-11-2015-0081/full/html
[cardiff]: https://orca.cardiff.ac.uk/id/eprint/189413/1/thesis-1616442.pdf
[epalli]: https://journals.e-palli.com/home/index.php/ajfti/article/download/9071/4490/57827
[isb]: https://eprints.exchange.isb.edu/id/eprint/2415/
[pead]: https://file.scirp.org/Html/20-1501629_88060.htm
[pead-large]: https://www.informahealthcare.com/doi/abs/10.1080/23322039.2021.1898112
[pead-nott]: https://eprints.nottingham.ac.uk/26569
[mf-live]: https://freefloat.substack.com/p/magic-formula-our-experience
[mf-for]: https://mpra.ub.uni-muenchen.de/126237/
[5paisa]: https://www.5paisa.com/blog/what-if-you-bought-every-stock-hitting-a-52-week-high
[high52]: https://www.scribd.com/document/694152012/SSRN-id4587697
[pau]: https://krishikosh.egranth.ac.in/items/f728acf8-50ce-4a3c-8e85-4d8a7d8f5b72
[sehgal]: https://www.emerald.com/insight/content/doi/10.1108/IJOEM-09-2023-1518/full/html
[insider]: https://nsearchives.nseindia.com/research/content/1516_BS3.pdf
[ff-200]: https://freefloat.substack.com/p/tactical-allocation
[mw-200]: https://www.moneyworks4me.com/blog/time-the-market-or-asset-allocation/?from=menu
[dual]: https://samasthiti.substack.com/p/indian-edition-of-the-dual-momentum
[supertrend]: https://www.share.market/buzz/insights/i-backtested-200000-trades-using-the-supertrend-indicator-here-is-what-actually-works
[stt]: https://www.bajajbroking.in/share-market-news/stt-ltcg-and-stcg-on-stocks-in-india-2026-tax-guide
[tax]: https://univest.in/blogs/capital-gains-tax-on-shares-fy-2026-27-stcg-ltcg-stt
[z-static]: https://support.zerodha.com/category/trading-and-markets/general-kite/kite-api/articles/static-ip
[z-algo]: https://zerodha.com/z-connect/?p=412673
[nse-nov]: https://www.angelone.in/news/market-updates/nse-limits-static-ip-access-in-retail-algo-trading-sets-penalties-for-brokers
[finnovate]: https://www.finnovate.in/learn/blog/tech-savvy-loophole-retail-algo-trading-nse
[pkscreener]: https://github.com/pkjmesra/PKScreener
[openalgo]: https://www.marketcalls.in/python/supertrend-backtest-on-sbin-with-the-openalgo-python-sdk.html
