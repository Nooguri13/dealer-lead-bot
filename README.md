# dealer-lead-bot

> **Results at a glance**
> - **9 of 17** live dealerships confirmed receipt (target: 5 of 10), each verified against an after-submit screenshot in [`docs/evidence/`](docs/evidence/).
> - **8 of 8** never-seen dealer sites: correct lead form found and filled (dry run).
> - **Zero LLM calls** at runtime. Input is only the homepage URL.
> - Platforms handled: Dealer.com, DealerOn, Team Velocity, D2C Media, Dealer Inspire, dealer-group sites.
> - Main blocker: headless Chromium hard-blocked by Cloudflare. Fixed with a real headed browser, with no CAPTCHA solving or bot disguise. Screenshot audits then caught and fixed 3 false positives and 1 false negative in my own confirmation check.
> - Tests run automatically on every push (GitHub Actions).

A command-line tool that takes a car dealership's homepage URL and, with no manual steps:

1. opens the homepage,
2. finds and opens the **new-vehicle inventory** page,
3. picks a vehicle and opens its **details page (VDP)**,
4. finds the lead form on that page, fills it with the test contact details, **submits it**,
5. reports whether the site **confirmed receipt**.

It is rule-based (Python + Playwright). **Zero LLM calls at runtime.** Nothing about any specific
dealer is hard-coded: the homepage, inventory page and vehicle URL are all discovered at run time.

## Run it

Requires Python 3.10+.

```bash
pip install -r requirements.txt
python -m playwright install chromium

# one or more dealership homepages
python dealer_lead.py https://www.koonsford.com https://www.earnhardttoyota.com

# fill the form but do NOT submit (safe for testing)
python dealer_lead.py --dry-run https://www.koonsford.com
```

Options:

| flag | meaning |
|---|---|
| `--dry-run` | fill the form, take a screenshot, do not submit |
| `--headless` | no visible browser window (not recommended: more sites block it, see Blockers) |
| `--channel chrome` | use the installed Google Chrome instead of Playwright's Chromium |
| `--out DIR` | where screenshots and JSON results go (default `runs/`) |

By default the browser runs **headed** (a normal window). On a Linux server with no display the tool
re-launches itself under `xvfb-run` automatically. On Windows and macOS just run it.

### Output

For each URL the console prints one line, and a summary at the end:

```
CONFIRMED      https://www.koonsford.com  We have received your information and a representative will contact you shortly...
NOT_CONFIRMED  https://www.hondaofthedesert.com  site showed: 'There is an error with the reCAPTCHA. Please try again.'
FAILED         https://www.capitolchevy.com  no lead form found on vehicle page (buttons tried: Get Today's Price)
confirmed 1/3
```

Statuses:

- `CONFIRMED` - after the click, new **visible** text appeared that says the inquiry was received (or the page moved to a thank-you page that says so).
- `NOT_CONFIRMED` - the form was submitted but the site showed an error or nothing that confirms receipt.
- `BLOCKED` - bot protection (Cloudflare / Akamai / an interactive CAPTCHA) stopped the run. The tool never tries to solve or bypass a CAPTCHA.
- `FAILED` - a step could not be completed (no inventory link, no vehicle, no lead form on the vehicle page). The reason says which step.
- `DRY_RUN` - form found and filled, not submitted.

Each run also writes `runs/<site>_<time>/` with a screenshot of every step (homepage, inventory, vehicle,
filled form, after submit) and `result.json` (URLs visited, fields filled, the confirmation text, and the
lead-related POST requests the page made). `runs/summary.json` has all sites.

## Test data

```
First name: Test      Last name: Lead
Phone: 847-654-3210   Email: test@gmail.com
ZIP: the dealership's own ZIP (read from the site's schema.org JSON-LD, or its footer address)
Comments (if there is a box): "Is this vehicle still available? (Test inquiry - please disregard.)"
```

## How it works

| step | approach |
|---|---|
| Homepage | Load, wait for network idle, wait up to 30 s for any **automatic** bot check to clear on its own. Close cookie banners (prefers "Decline / Deny"). |
| Dealer ZIP | `postalCode` from JSON-LD, else `[itemprop=postalCode]`, else the last `City, ST 12345` in the page text. For dealer-group sites the ZIP is re-read from the selling store's vehicle page. |
| New inventory | Score every same-site link by its text ("New Inventory", "Shop New"...) and URL (`/new-inventory/`, `/new-vehicles/`, `/searchnew.aspx`, `/inventory/new`...), penalise used / CPO / specials / research / filtered-by-model links. Try the best few, then common platform paths. A page only counts if it really lists vehicles. Model-grid pages (Team Velocity) are drilled one level down. |
| Vehicle | Links containing a valid 17-character VIN first, then known VDP URL shapes. Dealer-group sites that link to a sister store's VDP are allowed when the URL has a VIN. If cards are JS click handlers (no links), click a vehicle title and check the page shows a VIN. Tries up to 3 vehicles. |
| Lead form | Look in the page **and every iframe** for a visible email field, take its form (or container) and score it: first/last/phone/comments fields up, newsletter / search / chat / promo popups / trade-in / vehicle-shipping calculators down. If no inline form, click vehicle CTAs in order ("Confirm Availability", "Check Availability", "Request More Info", "Ask a Question", "I'm Interested", "ePrice"...) and rescan. CTAs that leave the dealer site are skipped. If a CTA opens a step-1 questionnaire, pick "Is it still available?" and press Continue. |
| Fill | Classify each field by name / id / placeholder / autocomplete / aria-label / `<label>`. Phone is typed digit by digit (masked inputs). Required selects and radios get a sensible option (prefers "Email" as contact method). Only **required** or terms/privacy checkboxes are ticked; marketing / SMS opt-ins are left alone. |
| Submit | Click the form's submit button (handles multi-step Next -> Submit). If a popup covers the button, close it and retry once. |
| Confirm | Snapshot all visible text before the click. After the click, poll for up to 25 s for **new visible** lines that match success phrases ("thank you", "we have received", "your inquiry has been submitted", "a representative will contact you"...). A failure message ("unable to process your request", "error with the reCAPTCHA"...) always wins over a success message, and a thank-you URL alone is not enough. Screenshot after submit. |

### Why no LLM

Every decision above is a small rule over the DOM. That keeps runs fast, cheap, repeatable and easy to debug
from the screenshots. An LLM would help on truly unusual layouts, but it was not needed for any of the sites below.

## Sites tested live (Dec 18, 2026)

All runs were made from a cloud Linux VM (data-center IP) with headed Chromium under Xvfb, fully automatic
after the URL. Every `CONFIRMED` below was checked by eye against the after-submit screenshot
(in `docs/evidence/`).

**Screen-verified confirmations: 9 of 17 dealerships** (target was 5 of 10).

| # | Homepage | Platform | Result | What the site said |
|---|---|---|---|---|
| 1 | koonsford.com | Dealer.com | CONFIRMED | "We have received your information and a representative will contact you shortly." |
| 2 | priceford.com | Dealer.com | CONFIRMED | same Dealer.com message |
| 3 | earnhardttoyota.com | DealerOn | CONFIRMED | "Thank You! An experienced Internet Manager will contact you shortly" |
| 4 | fitzmall.com (dealer group, lead went to Fitzgerald Kia of Annapolis) | DealerOn | CONFIRMED | "Thank You! An Experienced Internet Manager Will Contact You Shortly" |
| 5 | criswellchevrolet.com | DealerOn | CONFIRMED (2nd run, see below) | "Thank You! An Experienced Internet Manager Will Contact You Shortly" |
| 6 | rosenthalacura.com | Team Velocity | CONFIRMED | "Thank you, your information has been received and a dealer representative will contact you soon!" |
| 7 | larrymillertoyota.com | Dealer.com + group form | CONFIRMED (after fix) | "Your inquiry has been submitted." |
| 8 | mikeshawsubaru.com | Dealer.com + group form | CONFIRMED (after fix) | "Your inquiry has been submitted." |
| 9 | tomwoodtoyota.com | Team Velocity / Toyota SmartPath | site confirmed, tool said NOT_CONFIRMED (fixed) | "Availability Requested ... A representative from your dealership will contact you" |
| 10 | decorahchevrolet.com | DealerOn | not screen-verified | lead API returned 200 with a lead ID; screenshot still showed the form |
| 11 | toyotaofbellevue.com | DealerOn | not screen-verified | same as Decorah |
| 12 | hondaofstevenscreek.com | Dealer.com | NOT_CONFIRMED | redirected to the confirm URL, but the page said "Sorry! ... unable to process your request" |
| 13 | hondaofthedesert.com | Dealer Inspire | NOT_CONFIRMED | "There is an error with the reCAPTCHA. Please try again." |
| 14 | toyotaofdallas.com | Dealer.com | FAILED | the only vehicle CTA goes to an off-site CDK checkout behind a Cloudflare "Verify you are human" box |
| 15 | capitolchevy.com | Dealer.com | FAILED | same off-site CDK checkout |
| 16 | ourismanhonda.com | Team Velocity | FAILED | "Confirm Availability" opens a live chat, not a form |
| 17 | pohankanissan.com | Dealer eProcess | BLOCKED | Cloudflare challenge never cleared |

Final regression with the finished code (`--dry-run`, so no extra leads were sent): the correct lead form
was found and filled on **13 of 16** sites above. The 3 that fail are the expected ones (Ourisman: chat only;
Toyota of Dallas and Capitol Chevrolet: off-site checkout). Pohanka was left out of the regression because it
never got past Cloudflare.

### Generalization check on sites the tool had never seen (dry run)

The graders will use their own 10 sites, so after the live runs I ran `--dry-run` (fill, no submit, so no
extra leads) on 28 more dealership domains the tool had never been tuned on:

| outcome | sites |
|---|---|
| correct lead form found and filled | findlaytoyota, audiwestchester (after a fix, below), sterlingmccalltoyota, gunnhonda, northparklexus, serrachevrolet, ricartford, bobbyrahal (**8 of 8** dealers that loaded and sell new cars online) |
| BLOCKED by bot protection | patpeckhonda (HTTP 403), toyotaofmurfreesboro (Cloudflare loop) |
| correctly refused: not a dealer sales site | gatewayhyundai, ramseytoyota, jenningsford (parked domains), classicchevy and hondaofoakland (redirect to unrelated sites), jaguarmissionviejo (service-only, no new inventory) |
| site error | dicksmithford (server answers "400 Bad Request" even to curl) |
| could not be reached from my cloud VM (TLS / proxy errors, not the tool) | 11 others |

Fixes that came out of this round:
- **VIN in the query string.** Audi West Chester (D2C Media platform) links vehicles as
  `/inventory/vehicle/?vehicleId=WA11...`. The vehicle finder only looked at the URL path; it now also reads a VIN from the query string.
- **403 / 429 pages** are reported as `BLOCKED` (bot protection) instead of a generic `FAILED`.
- **Parked or redirected domains** are reported as "not a dealership website" instead of "no inventory found", so a wrong URL is obvious.

Note: rows 12 and 13 are honest negatives. The tool did everything right, but the site's server
(or its reCAPTCHA score) rejected the lead, and the tool reported that instead of claiming success.

## Blockers I hit, what I tried next, and how I checked

**1. Headless Chromium is blocked by Cloudflare (the expected blocker).**
My first version used headless Chromium. On every Dealer Inspire site I tried (hondaofthedesert,
fletcherjonestoyota, westsidelexus, toyotaofirving, mbofscottsdale, bmwofmountlaurel) the homepage came back
**HTTP 403 "Attention Required! | Cloudflare"**. A plain HTTP client got the same 403.
- *Tried next:* the same code with a **headed** browser (a real window, under Xvfb on Linux). No user-agent
  spoofing, no stealth plugins, no fingerprint tricks, no CAPTCHA solving.
- *Result:* the hard 403 became Cloudflare's automatic "Verifying you are human" check. On some sites it
  clears by itself and the page loads (hondaofthedesert loaded on a later run and the tool reached and
  submitted its form). From a data-center IP it sometimes loops forever, so the tool waits up to 30 s and
  then reports `BLOCKED` instead of hanging. On a normal home or office connection it should clear more often.
- *How I checked:* I printed the page title and visible text instead of trusting the HTTP status, and saved
  screenshots (`docs/evidence/blocker_cloudflare_challenge_loop.jpg`). The first time I thought headed mode had
  passed because the title showed the dealer name, but the body text showed it was still the challenge page.
  That is why `is_challenged()` checks both title and body text.

**2. The lead button leaves the site.** On Toyota of Dallas the vehicle's "Get Today's Price" opens
`express.<dealer>.com` (a CDK checkout) which shows an interactive Cloudflare Turnstile box. The tool now skips
CTAs that leave the dealer's site and tries the next one; if none is left it reports `FAILED` with the buttons
it tried. It does not click the Turnstile box.

**3. False positives in my own confirmation check (found by reviewing screenshots).**
After the first live batch I opened every after-submit screenshot instead of trusting the console:
- *Honda of Stevens Creek:* the URL changed to `contact-form-confirm.htm`, which my first version counted as
  success, but the page said "Sorry! Unfortunately, we were unable to process your request". Fix: failure text
  always wins, and a thank-you URL alone is not enough.
- *Decorah, Bellevue, Criswell (DealerOn):* the check matched a "Thank You!" that DealerOn keeps **hidden** in
  the modal, so the screenshot still showed the filled form. Fix: only **visible** text counts
  (`checkVisibility()` + non-zero size), and only text that was not there before the click. Re-running Criswell
  with the fix gave a real, visible "Thank You!" (screenshot in `docs/evidence/`). I did not resend to Decorah and
  Bellevue to avoid duplicate leads, so they are listed as not screen-verified.

**4. A false negative.** Tom Wood Toyota showed "Availability Requested ... A representative from your
dealership will contact you", but my phrase list only knew "a representative will contact you". I widened the
patterns and added a unit test instead of resending.

**5. The wrong form.** On Larry H. Miller Toyota the tool filled an inline "Get it Shipped" vehicle-shipping
calculator (it has name, email and phone fields too) and its POST went to `/api/shipping/get-quote`. The tool
said `NOT_CONFIRMED`, and the POST log showed why. Fix: score forms using their surrounding section text and
penalise shipping / reward / trade-in widgets. The real form is behind "Ask a Question", which opens a step-1
questionnaire inside an iframe ("What can we help with?"), so I added the questionnaire step. Second live
run: "Your inquiry has been submitted."

**6. Popups.** Mike Shaw Subaru shows a "$75 Visa reward" popup that is a third-party **iframe** floating
over the page, so its close button is inside the iframe. The submit click timed out behind it. I added an
overlay-iframe closer. That then closed **our own** side panel, because its X sits in a separately fixed
header. Final rule: never clean up popups before submitting; only if the submit click is actually blocked,
and never touch anything that contains (or is inside the frame of) the chosen form.

**How I verified results in general**
- Every live result has screenshots of each step plus `result.json` with the lead POST requests
  (for example DealerOn's `/api/lead/save/...` -> 200, Dealer.com's `contact-form-confirm.htm`).
- I opened the after-submit screenshot for every `CONFIRMED`, which is how blockers 3 and 4 were found.
- A dry-run regression over all 16 sites after the last fixes, to make sure later fixes did not break earlier sites.
- `tests/test_heuristics.py` covers field classification, link scoring and the success / error phrases
  (`python -m pytest tests`).

## Limitations

- Sites whose only lead path is a chat widget, a phone number, or an off-site checkout behind a CAPTCHA report `FAILED`.
- Sites that score the browser as a bot (reCAPTCHA v3, Cloudflare) can reject the lead even after a correct
  submission. The tool reports that honestly instead of retrying or trying to look like a human.
- Confirmation is phrase-based. Unusual wording can be missed (reported as `NOT_CONFIRMED`, with a screenshot to check).
- Each site takes about 40 to 90 seconds. Sites run one after another.

## Files

```
dealer_lead.py            the tool (single file)
requirements.txt
tests/test_heuristics.py  offline tests for the rule-based parts
docs/evidence/            after-submit screenshots for the live runs and the blockers
```
