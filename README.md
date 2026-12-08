# JOB-BOT

Finds PHP and Laravel developer jobs in Chennai, Bangalore/Bengaluru, and Coimbatore, then sends new matches to WhatsApp.

```
EventBridge Scheduler (every 5 min) ──► Lambda (Python) ──► 126 company career sites (Greenhouse, Lever, Ashby, SmartRecruiters, Workday)
                                            │           └──► Adzuna India search, every 15 min (optional)
                                            ├──► DynamoDB: remembers jobs already sent
                                            └──► WhatsApp Cloud API: one template message per new job

git push ──► GitHub Actions ──(OIDC, no keys)──► updates the Lambda code
```

## Files you edit

| File | What it controls |
|---|---|
| `bot/roles.txt` | Job titles to alert on, one per line |
| `bot/locations.txt` | Cities to alert on, one per line |
| `bot/companies.json` | Companies to watch (126 to start) |
| `bot/email_bridge.py` | Reads portal alert emails (Part E) |
| `tools/find_company.py` | Looks up a company and prints the line to add to `companies.json` |

The current title filters are in `bot/roles.txt`; locations are in `bot/locations.txt`. Change a file, commit, and push to `master`: GitHub Actions deploys code changes to Lambda.

---

## Part A. WhatsApp Cloud API setup

1. Create a Meta developer app, add the WhatsApp product, and connect a WhatsApp Business phone number. Follow [Meta's WhatsApp Business Platform guide](https://developers.facebook.com/documentation/business-messaging/whatsapp/overview).
2. From the WhatsApp API setup page, copy the **Phone Number ID**. Create a durable access token with WhatsApp messaging access; do not use an expiring temporary test token for the scheduled bot.
3. In WhatsApp Manager, create and get approval for a template named `job_alert`, language `en_US`, with one body containing five placeholders in this order: job title, company, location, posted date, and apply URL. For example: `New PHP/Laravel job: {{1}} at {{2}}. Location: {{3}}. Posted: {{4}}. Apply: {{5}}`.
4. Make sure the recipient has opted in to receive WhatsApp messages from your business. Use the recipient number in international format, digits only, including country code.
5. Add `WHATSAPP_PHONE_NUMBER_ID`, `WHATSAPP_ACCESS_TOKEN`, and `WHATSAPP_TO` to the Lambda environment variables. The template name and language default to `job_alert` and `en_US`.

The bot sends approved template messages through Meta's `/messages` API. Template messages are used for scheduled alerts outside an open customer-service conversation. See [Meta's template documentation](https://developers.facebook.com/docs/graph-api/reference/whats-app-business-hsm).

## Part B. AWS setup in the console (once, region Mumbai `ap-south-1`)

**B1. DynamoDB table**
1. DynamoDB → Create table → name `jobbot-seen`, partition key `id` (String).
2. Table settings → Customize → Capacity mode **On-demand** → Create.
3. Open the table → Additional settings → Time to Live → Turn on → attribute `expires`.

**B2. IAM role for Lambda**
1. IAM → Roles → Create role → AWS service → **Lambda**.
2. Add the managed policy `AWSLambdaBasicExecutionRole` → name `jobbot-lambda-role` → Create.
3. Open the role → Add permissions → Create inline policy → JSON (put your account id):
   ```json
   {
     "Version": "2012-10-17",
     "Statement": [{
       "Effect": "Allow",
       "Action": ["dynamodb:GetItem", "dynamodb:PutItem"],
       "Resource": "arn:aws:dynamodb:ap-south-1:<ACCOUNT_ID>:table/jobbot-seen"
     }]
   }
   ```
   Name it `jobbot-dynamodb`.

**B3. Lambda function**
1. Make the first zip on your machine (contents of `bot/` at the root of the zip):
   ```bash
   cd bot && zip -r ../bot.zip . -x "__pycache__/*" && cd ..
   ```
2. Lambda → Create function → name `jobbot`, runtime **Python 3.12**, existing role `jobbot-lambda-role`.
3. Code → Upload from → .zip file → `bot.zip`.
4. Runtime settings → Handler `handler.lambda_handler`.
5. Configuration → General → Timeout **2 min**, memory **512 MB** (126 companies are read in parallel; still inside the free tier).
6. Configuration → Environment variables:
   | Key | Value |
   |---|---|
   | `TABLE_NAME` | `jobbot-seen` |
   | `WHATSAPP_PHONE_NUMBER_ID` | from Meta WhatsApp API Setup |
   | `WHATSAPP_ACCESS_TOKEN` | durable Meta access token |
   | `WHATSAPP_TO` | opted-in recipient number, international digits only |
   | `WHATSAPP_TEMPLATE_NAME` | `job_alert` (optional if using this default) |
   | `WHATSAPP_LANG_CODE` | `en_US` (optional if using this default) |
   | `WHATSAPP_API_VERSION` | `v27.0` (optional if using this default) |
7. Test tab → event `{}` → Test. Check CloudWatch for the JSON summary and any errors. On the first run against a fresh DynamoDB table, the bot remembers current matching jobs without sending them; later runs alert on newly found jobs.

**B4. Keep logs cheap**
CloudWatch → Log groups → `/aws/lambda/jobbot` → Actions → Edit retention → **1 week**.

**B5. Schedule**
1. EventBridge → Scheduler → Schedules → Create schedule → name `jobbot-every-5-min`.
2. Recurring → Rate-based → `5` minutes → Flexible time window **Off** → Next.
3. Target: **AWS Lambda Invoke** → function `jobbot` → Next.
4. Permissions: Create new role for this schedule → Create.

## Part C. GitHub Actions deploy with OIDC (no access keys)

**C1. Repo**
This project is hosted at [Moovendiran0217/JOB-BOT](https://github.com/Moovendiran0217/JOB-BOT) and deploys from the `master` branch.

**C2. Trust GitHub in AWS (once per AWS account)**
IAM → Identity providers → Add provider → **OpenID Connect**
- Provider URL: `https://token.actions.githubusercontent.com`
- Audience: `sts.amazonaws.com`

**C3. Deploy role**
1. IAM → Roles → Create role → **Web identity** → provider `token.actions.githubusercontent.com`, audience `sts.amazonaws.com`.
2. GitHub owner: `Moovendiran0217`, repository: `JOB-BOT`, branch: `master` → Next. The OIDC subject must be `repo:Moovendiran0217/JOB-BOT:ref:refs/heads/master`.
3. Skip managed policies → name `github-jobbot-deploy` → Create.
4. Open the role → Create inline policy → JSON:
   ```json
   {
     "Version": "2012-10-17",
     "Statement": [{
       "Effect": "Allow",
       "Action": ["lambda:UpdateFunctionCode", "lambda:GetFunction", "lambda:GetFunctionConfiguration"],
       "Resource": "arn:aws:lambda:ap-south-1:<ACCOUNT_ID>:function:jobbot"
     }]
   }
   ```
   Name it `deploy-jobbot`. Copy the role **ARN**.

**C4. Tell GitHub the role**
Repo → Settings → Secrets and variables → Actions → **Secrets** tab → New repository secret:
`AWS_ROLE_ARN` = the role ARN from C3. The workflow reads this value from GitHub Actions secrets.

**C5. Test**
Repo → Actions → **Deploy JOB-BOT** → Run workflow. All steps green means Lambda received the latest code. A push to `master` that changes `bot/**` also triggers deployment.

## Adding companies (towards 500+)

```bash
python3 tools/find_company.py stripe "pure storage" razorpay
python3 tools/find_company.py https://hitachi.wd1.myworkdayjobs.com/hitachi
```

- For a company name, the tool checks Greenhouse, Lever, Ashby and SmartRecruiters and prints a ready line.
- For Workday companies, open their careers page, go to the job list, copy the link (it contains `myworkdayjobs.com`) and pass it to the tool.
- Paste the printed line into `bot/companies.json`, commit and push.
- Companies on other systems (Oracle, SuccessFactors, Taleo, their own sites) can't be added this way; Adzuna (Part D) covers many of their postings.

## Part D. Adzuna: many more Indian companies and job boards (optional, free)

1. Go to **developer.adzuna.com** → sign up → create an application.
2. Copy the **App ID** and **App Key**.
3. Lambda → Configuration → Environment variables → add:
   | Key | Value |
   |---|---|
   | `ADZUNA_APP_ID` | your App ID |
   | `ADZUNA_APP_KEY` | your App Key |
   | `ADZUNA_EVERY_MINUTES` | `15` (raise to `30` if Adzuna ever returns rate-limit errors) |
4. Lambda → Test. Adzuna runs only on runs whose minute falls in its slot (0, 15, 30, 45), so check the logs over the next 15 minutes for `Adzuna` in the results.

Adzuna uses the same `roles.txt` and `locations.txt` as everything else. Its first search only remembers existing jobs, like the company feeds.

## Part E. LinkedIn, Naukri, Indeed, Foundit, Instahyre alerts in WhatsApp (optional)

The bot never logs in to these sites. It reads the **job-alert emails they send you**, picks out the jobs, filters them with `roles.txt` and `locations.txt`, and sends new ones to WhatsApp.

**How fast:** as fast as each portal emails you. Their mobile-app push alerts are usually quicker, so keep those on too.

**What the bot filters out:**
- Jobs whose title isn't in `roles.txt`, or whose city isn't in `locations.txt`
- Jobs it has already sent (a repost of a job you've seen won't come again)
- Old Naukri jobs: Naukri job links start with the posting date, so anything older than `MAX_AGE_DAYS` is dropped

### E1. Set the portal alerts to "new jobs only"

| Portal | Steps |
|---|---|
| LinkedIn | Jobs → search `Laravel Developer` → location `Chennai` → **Date posted: Past 24 hours** → **Sort by: Most recent** → **Set alert**. Repeat for Bangalore, Coimbatore and `PHP Developer`. Then Jobs → Manage job alerts → email **on** |
| Naukri | Search with filters → **Freshness: Last 1 day** → **Create Job Alert** → email on |
| Indeed | Search → **Date posted: Last 24 hours** → sort by **date** → **Get new jobs for this search** |
| Foundit, Instahyre | Search with your role and city → create a job alert with email on |

### E2. Gmail App Password

Safest: use a **separate Gmail account** just for job alerts (point the portal alerts there, or forward them there with a Gmail filter). The App Password can read the whole mailbox it belongs to.

1. Google Account → Security → turn on **2-Step Verification**.
2. Google Account → search **App passwords** → create one named `jobbot` → copy the 16-character password.

### E3. Lambda environment variables

| Key | Value |
|---|---|
| `GMAIL_ADDRESS` | the Gmail address that receives the alerts |
| `GMAIL_APP_PASSWORD` | the 16-character App Password (no spaces) |
| `EMAIL_LOOKBACK_DAYS` | `2` |

The first run only remembers the alert emails already in the inbox; after that, each new alert email's matching jobs go to WhatsApp. The bot only searches emails from linkedin.com, naukri.com, indeed.com, foundit.in and instahyre.com, opens them read-only, and never marks them as read.

To stop: delete `GMAIL_APP_PASSWORD` from Lambda and revoke the App Password in your Google Account.

## Part F. Portal notifications on your phone (do this once)

These push alerts are the fastest way to hear about LinkedIn and Naukri jobs. Use the same roles and cities as `roles.txt` and `locations.txt`.

**LinkedIn (app)**
1. Jobs → search `Laravel Developer` → location `Chennai`.
2. Filters: **Date posted: Past 24 hours**, **Sort by: Most recent**, Experience level: Associate / Mid-Senior.
3. Turn on **Set alert** (job alert).
4. Repeat for `Bangalore` and `Coimbatore`, then search `PHP Developer` too.
5. Me → Settings → Notifications → **Searching for a job** → Job alerts → **Push on**, Email on.
6. Profile → Open to work → job titles and locations filled in (recruiters only).

**Naukri (app)**
1. Search `Laravel Developer` → Location `Chennai, Bangalore, Coimbatore` → Experience `3` → Freshness **Last 1 day**.
2. **Create Job Alert** (save the search) → email on.
3. Profile → Settings → Notifications → job alerts and recruiter messages **on**; allow notifications for the Naukri app in phone settings.
4. Update your profile (even one word) 2 to 3 times a week so you appear in recruiter searches.

**Indeed (app)**
1. Search `PHP Developer`, location `Chennai` → Date posted **Last 24 hours** → sort by **Date**.
2. **Get new jobs for this search** → notifications and email on. Repeat for your other cities and roles.

**Foundit, Instahyre, Hirist**
Search your role and city → create a job alert → turn on app and email notifications.

**Phone settings (Android)**
Settings → Apps → LinkedIn / Naukri / WhatsApp → Notifications **allowed**, Battery **Unrestricted**. Without this, alerts can arrive late.

**WhatsApp chat**
Pin the WhatsApp Business chat and make sure notifications aren't muted.

## All Lambda environment variables

| Key | Required | Value |
|---|---|---|
| `TABLE_NAME` | yes | `jobbot-seen` |
| `WHATSAPP_PHONE_NUMBER_ID` | yes | Meta WhatsApp API Setup page |
| `WHATSAPP_ACCESS_TOKEN` | yes | durable Meta access token |
| `WHATSAPP_TO` | yes | opted-in recipient phone number, international digits only |
| `WHATSAPP_TEMPLATE_NAME` | no | `job_alert` (approved template with five body variables) |
| `WHATSAPP_LANG_CODE` | no | `en_US` (must match the template language) |
| `WHATSAPP_API_VERSION` | no | `v27.0` |
| `MAX_AGE_DAYS` | no | `1` (default): skip jobs posted more than about a day ago |
| `ADZUNA_APP_ID`, `ADZUNA_APP_KEY` | no | Part D |
| `ADZUNA_EVERY_MINUTES` | no | `15` |
| `GMAIL_ADDRESS`, `GMAIL_APP_PASSWORD` | no | Part E |
| `EMAIL_LOOKBACK_DAYS` | no | `2` |

## Daily use

```bash
# example: also watch Hyderabad
echo "Hyderabad" >> bot/locations.txt
git add bot/locations.txt
git commit -m "Watch Hyderabad"
git push
```

## Cost

Within the AWS free tier: about 8,600 Lambda runs a month, tiny DynamoDB usage, logs kept one week.
To stop: disable the schedule in EventBridge Scheduler.

## Scope

The bot reads only public job-board feeds that companies publish for their own careers pages. It doesn't scrape LinkedIn or Naukri, whose terms forbid automated access; keep those apps' alerts on as well.
