# DevOps job alert bot

Sends a Telegram message within about 5 minutes of a company publishing a matching job.

```
EventBridge Scheduler (every 5 min) ──► Lambda (Python) ──► public job feeds
                                            │                (Greenhouse, Lever, Ashby, SmartRecruiters)
                                            ├──► DynamoDB: remembers jobs already sent
                                            └──► Telegram: one message per new job

git push ──► GitHub Actions ──(OIDC, no keys)──► updates the Lambda code
```

## Files you edit

| File | What it controls |
|---|---|
| `bot/roles.txt` | Job titles to alert on, one per line |
| `bot/locations.txt` | Cities to alert on, one per line |
| `bot/companies.json` | Companies to watch |

Change a file, commit, push to `main`: GitHub Actions deploys it to Lambda in about a minute.

---

## Part A. Telegram bot and chat id

1. In Telegram open **@BotFather** → `/newbot` → copy the token.
2. Open your bot (search its username), press **Start**, then send `hi`.
3. Open `https://api.telegram.org/bot<TOKEN>/getUpdates` within a few minutes.
4. Copy the number after `"chat":{"id":`. That's your chat id.

If the result is `{"ok":true,"result":[]}`:
- You haven't messaged the bot yet, or you messaged a different bot. Press **Start** in *your* bot, send `hi`, reload the page.
- Check that the token in the URL belongs to that bot (@BotFather → `/mybots`).
- If a webhook was ever set, clear it: `https://api.telegram.org/bot<TOKEN>/deleteWebhook`, send `hi` again, reload.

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
5. Configuration → General → Timeout **1 min**, memory **128 MB**.
6. Configuration → Environment variables:
   | Key | Value |
   |---|---|
   | `TABLE_NAME` | `jobbot-seen` |
   | `TELEGRAM_BOT_TOKEN` | your token |
   | `TELEGRAM_CHAT_ID` | your chat id |
7. Test tab → event `{}` → Test. The log should end with `{"companies": 14, ..., "errors": []}`. The first run only remembers existing jobs (no messages).

**B4. Keep logs cheap**
CloudWatch → Log groups → `/aws/lambda/jobbot` → Actions → Edit retention → **1 week**.

**B5. Schedule**
1. EventBridge → Scheduler → Schedules → Create schedule → name `jobbot-every-5-min`.
2. Recurring → Rate-based → `5` minutes → Flexible time window **Off** → Next.
3. Target: **AWS Lambda Invoke** → function `jobbot` → Next.
4. Permissions: Create new role for this schedule → Create.

## Part C. GitHub Actions deploy with OIDC (no access keys)

**C1. Repo**
Create a GitHub repo (for example `devops-job-bot`) and push this folder to `main`.

**C2. Trust GitHub in AWS (once per AWS account)**
IAM → Identity providers → Add provider → **OpenID Connect**
- Provider URL: `https://token.actions.githubusercontent.com`
- Audience: `sts.amazonaws.com`

**C3. Deploy role**
1. IAM → Roles → Create role → **Web identity** → provider `token.actions.githubusercontent.com`, audience `sts.amazonaws.com`.
2. GitHub organization: `Prasanth1404`, repository: `devops-job-bot`, branch: `main` → Next.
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
Repo → Settings → Secrets and variables → Actions → **Variables** tab → New variable
`AWS_ROLE_ARN` = the role ARN from C3.

**C5. Test**
Repo → Actions → **Deploy job bot** → Run workflow. All steps green means the Lambda now runs your latest code.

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
