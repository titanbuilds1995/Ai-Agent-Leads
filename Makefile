PY := .venv/bin/python
.PHONY: distress-list distress-clean comps-vs-me live-board follow-up-audit comments-now deck deck-list medical medical-list product-clean product-clean-list condition-check condition-list deliverability verify-list buyers-contacts-email buyers-contacts buyers-status buyers-area buyers-build clean-board clean-board-list site-1031 om-strays om-links buyer-brief commercial-round commercial-sheets commercial commercial-sample commercial-offline follow-ups eod-report comps-loop comps-check claude-login claude-check approvals-now setup test init-db run-daily check-replies report status install-cron webhook gmail-auth gmail-test doctor dashboard sync-dashboard demo clean-demo

setup:            ## create venv + install deps (python3.11)
	test -d .venv || uv venv --python 3.11 .venv || python3.11 -m venv .venv
	$(PY) -m pip install -q -r requirements.txt 2>/dev/null || uv pip install --python $(PY) -r requirements.txt
	$(PY) -m pip install -q -r requirements-scraper.txt 2>/dev/null || uv pip install --python $(PY) -r requirements-scraper.txt || echo "WARN: HomeHarvest (free scraper) did not install; the other sources still work"
	test -f .env || cp .env.example .env
	$(PY) -m titan.cli init-db

test:
	$(PY) -m pytest -q

init-db:
	$(PY) -m titan.cli init-db

run-daily:        ## 5:30am: scrape → score → value → rank → enrich → outreach
	$(PY) -m titan.cli run-daily

check-replies:    ## every 15 min: read mailbox, act on replies, flush queued texts
	$(PY) -m titan.cli check-replies

report:           ## 7:00am: reports/YYYY-MM-DD.md + email
	$(PY) -m titan.cli report

eod-report:       ## the end-of-day report now (moves off Fresh Leads, deletes, calls, emails, the 25-a-day goal); 7pm ET on its own
	$(PY) -m titan.cli end-of-day

status:
	$(PY) -m titan.cli status

install-cron:
	$(PY) -m titan.cli install-cron

cron-preview:
	$(PY) -m titan.cli install-cron --dry-run

webhook:          ## Twilio inbound endpoint on :8080 (expose with ngrok or the VPS IP)
	$(PY) -m titan.cli webhook

gmail-auth:       ## one-time OAuth for the outreach mailbox
	$(PY) -m titan.cli gmail-auth

gmail-test:       ## one test draft in the outreach mailbox, to itself (sends nothing)
	$(PY) -m titan.cli gmail-test

dashboard:        ## open the dashboard in your browser from this machine (live, no password, no Vercel)
	$(PY) -m titan.cli dashboard

live-board:       ## the website's hourly live board now (card moves, approved, skipped, emails, offers) + today's hours printed here
	$(PY) -m titan.cli live-board --print

sync-dashboard:   ## push the dashboard snapshot to Vercel Blob now (also runs after every run-daily / check-replies / report)
	$(PY) -m titan.cli sync-dashboard

mls-shortlist:    ## rank an MLS hot sheet: make mls-shortlist CSV=~/Downloads/hotsheet.csv
	$(PY) -m titan.cli mls-shortlist "$(CSV)"

scrape-test:      ## quick live check of the free scraper: make scrape-test (or LOC="Hollywood, FL")
	$(PY) -m titan.cli scrape-test "$(or $(LOC),33023)"

wake-evening:     ## wake the Mac at 6:55pm every day so the 7pm end-of-day report goes out (one-time, asks for your Mac password)
	sudo pmset repeat wakeorpoweron MTWRFSU 05:25:00 wakeorpoweron MTWRFSU 18:55:00
	@echo "Done. The Mac wakes at 5:25am and 6:55pm. Keep it plugged in; a closed MacBook lid only wakes if an external screen or keyboard is attached."

automate:         ## daily 5:30am run + 7am report email, and wake the Mac at 5:25 (asks for your Mac password once)
	$(PY) -m titan.cli install-cron
	sudo pmset repeat wakeorpoweron MTWRFSU 05:25:00
	@echo "(the Mac must also be awake at 7pm for the end-of-day report: add that wake with 'make wake-evening')"
	@echo "Done. Keep the Mac plugged in. Check: crontab -l ; pmset -g sched"

claude-login:     ## log the background jobs in to Claude (token saved in .env, tested like cron); fixes "Not logged in" on Asana
	env -u ANTHROPIC_API_KEY $(PY) -m titan.cli claude-login

claude-check:     ## is the background jobs' Claude login working? (tests the token in .env like cron)
	env -u ANTHROPIC_API_KEY $(PY) -m titan.cli claude-login --test-only

comments-now:     ## read my card comments now (rewrites, numbers, offer drafts); sends nothing
	$(PY) -m titan.cli comments

approvals-now:    ## run one approvals round now (rewrites commented cards, sends approved ones in the window)
	$(PY) -m titan.cli approvals

follow-ups:       ## follow-up sequence (3 emails over ~15 days, same thread) to every silent agent whose house is still for sale; ARGS=--dry-run to preview
	$(PY) -m titan.cli follow-ups $(ARGS)
follow-up-audit:  ## every first email sent and where its follow-ups stand, with the reason (reads only; ARGS=--all prints all)
	$(PY) -m titan.cli follow-ups --audit $(ARGS)

books-review:     ## read every broker answer + the books on file for Rodrigo now (runs on every round on its own); make books-review ARGS=--all redoes them
	$(PY) -m titan.cli books-review $(ARGS)

clean-board:      ## Fresh Leads clean-up now: houses under contract / sold / off market move to Skip (runs every morning too)
	$(PY) -m titan.cli clean-board

clean-board-list: ## only print which Fresh Leads houses are no longer for sale (moves nothing)
	$(PY) -m titan.cli clean-board --list

product-clean:    ## no 55+ communities / townhouses: rule them out now and move their cards to Skip (runs every morning too)
	$(PY) -m titan.cli product-clean

product-clean-list: ## only print which cards the 55+ / townhouse rule would take off the board (moves nothing)
	$(PY) -m titan.cli product-clean --list

condition-check:  ## Claude looks at the listing photos now: freshly renovated / really good houses leave Fresh Leads (ARGS=--all for the whole board)
	$(PY) -m titan.cli condition-check $(ARGS)

condition-list:   ## same look, but only prints what it would take off (moves nothing; the looks are saved, so nothing is paid twice)
	$(PY) -m titan.cli condition-check --list $(ARGS)

distress-list:    ## how many waiting houses show distress + which Fresh Leads cards do not (prints only, moves nothing)
	$(PY) -m titan.cli distress --list

distress-clean:   ## move Fresh Leads cards whose listing shows no distress (or reads renovated / move-in ready) to Skip
	$(PY) -m titan.cli distress

backup-lane:      ## pending houses that fit our criteria: write the backup emails (Fresh Leads), draft check-ins, watch for back-on-market
	$(PY) -m titan.cli backup-lane

backup-list:      ## only print which pending houses are in the backup lane and who is ready for an email (changes nothing)
	$(PY) -m titan.cli backup-lane --list

learn-loop:       ## daily learning loop now: your skips / edits / approvals, the answers, the offers -> outreach order + the writer's playbook
	$(PY) -m titan.cli learn-loop $(ARGS)

learn-check:      ## print what the loop learned so far (scorecard, playbook, weights); runs nothing
	$(PY) -m titan.cli learn-loop --list

comps-loop:       ## comp-quality loop now: back-test the comp rules on real sales, tune, re-value the board, Claude review
	$(PY) -m titan.cli comps-loop

comps-vs-me:      ## the engine's numbers next to the prices Rodrigo set himself (reads only; reports/comps_vs_me.csv)
	$(PY) -m titan.cli comps-vs-me

comps-check:      ## measure comp accuracy only (no tuning, no Claude, nothing posted)
	$(PY) -m titan.cli comps-loop --no-tune --no-claude --no-asana

score-test:       ## score 3 stored listings through Claude Code (your plan, no API spend)
	env -u ANTHROPIC_API_KEY $(PY) -m titan.cli score-test

deliverability:   ## why our mail lands in spam: this mailbox's sends / blasts / bounces + SPF, DKIM, DMARC of the domain (ARGS=--days 60)
	$(PY) -m titan.cli deliverability $(ARGS)

verify-list:      ## clean a list of addresses BEFORE anyone sends to it: FILE=path.csv -> path.clean.csv / .dead.csv / .unknown.csv (free MX + SMTP checks)
	$(PY) -m titan.cli deliverability --verify "$(FILE)" --no-dns --no-mailbox

doctor:           ## check every credential + setting the live run needs; prints pass/fail and the fix for each
	$(PY) -m titan.cli doctor

demo:             ## full pipeline on fixture data, no credentials needed, into demo_titan_leads.db
	TITAN_DB=demo_titan_leads.db $(PY) -m titan.cli run-daily --fixture tests/fixtures/listings_sample.json --comps-fixture tests/fixtures/sold_comps_sample.json --offline
	TITAN_DB=demo_titan_leads.db $(PY) -m titan.cli report --no-email --print
	TITAN_DB=demo_titan_leads.db $(PY) -m titan.cli status

clean-demo:
	rm -f demo_titan_leads.db demo_titan_leads.db-*

commercial-sample: ## 1031 buyer screen, cheap sanity check: ~15 LoopNet rows per asset family, 10 scored listings over 3+ counties printed (pennies on Apify)
	$(PY) -m titan.cli commercial --sample 15 --no-asana

commercial:       ## 1031 buyer screen, FULL statewide LoopNet pull → reports/commercial/<date>/ (master.xlsx, top25_1031.pdf, broker_contacts.csv) + Asana cards. Costs Apify credit.
	$(PY) -m titan.cli commercial --full --email

commercial-offline: ## re-score the last saved LoopNet rows without pulling: make commercial-offline RAW="raw/2026-11-08_*loopnet*.json"
	$(PY) -m titan.cli commercial --no-asana --from-raw $(RAW)

commercial-blast: ## queue the no-cap question for every in-box broker without a cap rate (one email per broker); the approvals rounds send it from Charles@
	$(PY) -m titan.cli commercial-blast --build --list

medical:          ## the medical campaign: LoopNet medical pull (about a dollar) → "Titan 1031 · Medical" board → one request for the financials per broker, queued for Charles@
	$(PY) -m titan.cli commercial-medical $(ARGS)

medical-list:     ## what the medical campaign would do (listings + the emails), nothing pulled, posted or queued
	$(PY) -m titan.cli commercial-medical --list

deck:             ## the new deck: LoopNet at $$9M to $$12M through the 1031 screen, the New Deck board, the eight-cap question queued per broker (costs Apify credit). ARGS=--no-pull / --no-queue
	$(PY) -m titan.cli commercial-deck --email $(ARGS)

deck-list:        ## what the new deck holds and what a run would email; pulls, posts and queues nothing
	$(PY) -m titan.cli commercial-deck --list

commercial-sheets: ## the top listings still missing their LoopNet sheet + the prompt for a Claude in Chrome session on this Mac (make commercial-sheets TOP=15)
	$(PY) -m titan.cli commercial-sheets --top $(or $(TOP),15)

commercial-round: ## one round of the 1031 board now: send the OM requests in "Approved · send OM request", read the brokers' answers, file the books
	$(PY) -m titan.cli approvals

om-links:         ## open the Dropbox / Drive / OneDrive links brokers sent, file the documents on the deal and read them (Mac; logins never)
	$(PY) -m titan.cli om-links $(ARGS)

om-strays:        ## find broker answers that came as a NEW email (not a reply) and put them on their 1031 cards; prints who
	$(PY) -m titan.cli om-strays $(ARGS)

site-1031:        ## republish the 1031 page's data from this Mac's database (no Apify spend): the process tab, deals, columns
	$(PY) -m titan.cli commercial-site

buyer-brief:      ## one-page PDF for the 1031 buyer and his agent: what we found, this week's plan, what we need from them → reports/commercial/
	$(PY) -m titan.cli buyer-brief


ADDR ?= 82 Tortuga Rd, Palm Springs, FL 33461
RADIUS ?= 1.5
MONTHS ?= 24
buyers-area:      ## free: every sale / listing around a deal + listing agents → reports/buyers/<street>/area_sales.csv (ADDR="..." RADIUS=1.5 MONTHS=24). Next: docs/prompts/cash_buyers_llc.md in Chrome
	$(PY) -m titan.buyers area "$(ADDR)" --radius $(RADIUS) --months $(MONTHS)

buyers-contacts:  ## every contact from the Facebook run + the owners / LLC people / agents around Tortuga in ONE spreadsheet (reports/buyers/ALL_CONTACTS.xlsx), opens it
	$(PY) -m titan.buyers contacts x

buyers-contacts-email: ## same spreadsheet, also emailed to you (REPORT_TO) from Charles@
	$(PY) -m titan.buyers contacts x --email

buyers-status:    ## how far the buyer jobs got (Tortuga LLC run + Facebook groups run)
	$(PY) -m titan.buyers status x

buyers-build:     ## rank the cash buyers (LLCs), the people behind them and their agents from what the Chrome step filled in (ADDR="..." PRICE=269900)
	$(PY) -m titan.buyers build "$(ADDR)" $(if $(PRICE),--price $(PRICE),)
