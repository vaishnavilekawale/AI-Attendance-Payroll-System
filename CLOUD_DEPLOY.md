# Free cloud deployment (Render + Neon) — no data loss, no card

Render's free web service has an **ephemeral disk**: everything written next to the app
(SQLite DB, face photos, trained model, payslips, backups) is deleted on every restart,
redeploy and 15-minute sleep. This setup keeps **all of it inside a free Neon Postgres
database** instead, using `storage_sync.py`.

| What | Where it lives now |
|---|---|
| Employees, attendance, payroll … | Neon Postgres tables (as before, just Postgres instead of SQLite) |
| Face photos (already AES-encrypted), `face_data.pkl`, `embeddings_cache.pkl`, payslips, `license.lic` | Neon table `stored_files` (restored to disk at every start) |
| Backups | Neon itself + a daily encrypted `pg_dump` kept 14 days by GitHub Actions |

"AI training" in AIAPS = computing face embeddings from the stored photos with a
pre-trained, lightweight OpenCV model (YuNet detector + SFace recognizer, ~38 MB, RAM ~150 MB,
no TensorFlow - see `lite_face.py`). The photos are the training data, so keeping the photos keeps
everything; the embeddings cache is restored too, so a restart does not re-encode all photos.

## 1. Neon (database) — free, no card
1. Sign up at neon.tech → create a project → copy the **connection string**
   (`postgresql://user:pass@ep-xxxx.neon.tech/neondb?sslmode=require`).
2. Free storage is about 1 GB per project. Photos are compressed JPEGs; roughly
   1–2 MB per employee, so a few hundred employees fit.

## 2. Render (web service)
Environment variables (Render → your service → Environment):

| Variable | Value |
|---|---|
| `DATABASE_URL` | the Neon connection string |
| `STORAGE_BACKEND` | `db` |
| `SECRET_KEY` | any long random string (**must be fixed**, otherwise it changes on every restart) |
| `FACE_DATA_ENCRYPTION_KEY` | a Fernet key, create once: `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"` — **never change or lose it**, photos cannot be decrypted without it |
| `FLASK_ENV` | `production` |
| `CRON_TOKEN` | a long random string (enables `/cron/<token>`) |
| `STORAGE_LIMIT_MB` | optional, default `700` |
| `MAIL_*`, `COMPANY_NAME` … | as in `.env.example` |

**Build command** (installs packages and downloads the two face models):
```
pip install -r requirements.txt && python scripts/download_face_models.py
```

**Start command (one process only):**
```
gunicorn app:app --workers 1 --threads 2 --timeout 300
```
(`waitress-serve --host=0.0.0.0 --port=$PORT --threads=4 app:app` also works.)
Keep the single process: `storage_sync` assumes one process, and the free 512 MB is enough for
the lite face engine (about 150 MB). The old DeepFace/TensorFlow engine does **not** fit in 512 MB
(set `FACE_BACKEND=deepface` only on a host with 1 GB+ RAM and add its packages to `requirements.txt`).

> ⚠️ The variable name must be exactly `STORAGE_BACKEND` (not `FILE_STORE` or anything else) with
> value `db`. After deploy, the log must contain `storage_sync: ACTIVE`, and `/storage-status`
> must show `enabled: true`.

Optional face / scheduler variables: `FACE_STRICT_MAX_TOLERANCE` (default `0.45`, lower = stricter),
`SCHEDULER_TIMEZONE` (default `Asia/Kolkata`).

## 3. Keep it awake + daily flush (cron-job.org, free)
Create two jobs at cron-job.org:
* every 10 minutes: `https://YOUR-APP.onrender.com/cron/<CRON_TOKEN>`
* daily 02:00: `https://YOUR-APP.onrender.com/cron/<CRON_TOKEN>?task=backup`

> ⚠️ **For the every-10-minutes keep-alive jobs (and the vendor `/healthz` one) open the job → _Advanced_ → set _Request method_ to `HEAD`.**
> While a free Render service is asleep, Render answers with a large HTML "Application loading" page. cron-job.org
> aborts anything over its output limit with **"Response data too big"**, and after ~26 failures it disables the job
> (you get a *"Cronjob disabled automatically"* e-mail). A `HEAD` request returns no body, so this can no longer happen,
> and it still wakes the service. Also tick **Save responses: off** and keep *Notify on failure* on.
> The daily `?task=backup` job needs the JSON answer, so keep it as `GET` (the app is awake by then thanks to the 10-minute job).
> If a job was already disabled: cron-job.org → *Cronjobs* → open it → switch **Enable job** back on.

Optional second pinger: `.github/workflows/keepalive.yml` (GitHub Actions) pings every ~10 minutes and discards the body.
Add the secrets `APP_URL`, `CRON_TOKEN` (and optionally `VENDOR_URL`) in the repo settings.

(Free Render gives 750 instance-hours/month, enough for one always-on service.)

## 4. Off-site backup (GitHub Actions, free)
Push the project to a **private** GitHub repo and add the repository secrets listed at the
top of `.github/workflows/db-backup.yml` (`DATABASE_URL`, `BACKUP_PASSPHRASE`, optional
`APP_URL`, `CRON_TOKEN`). It runs daily and can be started manually (Actions → *Run workflow*).
Keep `BACKUP_PASSPHRASE` somewhere safe. Restore:
```
gpg -d aiaps_YYYY-MM-DD.sql.gz.gpg | gunzip | psql "$NEW_DATABASE_URL"
```

## 5. Check that it works
* Log in as admin → open `/storage-status`: `enabled: true`, `restored: true`, `used_mb`, `percent`.
* After switching to the lite face engine, every employee must **register their face again**
  (old DeepFace embeddings do not match the new model).
* Register an employee with photos, then Render → *Manual Deploy → Clear cache & deploy*.
  The employee and the photos must still be there and recognition must still work.
* Storage ≥ 80 % full shows a warning in `last_error`; at the limit new files are **not**
  saved (nothing is deleted) — free space or raise `STORAGE_LIMIT_MB` (Neon plan permitting).

## Good to know
* The first request after a long sleep is slow (the app boots, restores files, loads models).
* `.env` is never stored in the database; secrets belong in Render's Environment tab.
* The Settings → Backup "Run backup now" button now means "save all files to the database now".
* Desktop installs are unaffected: without `STORAGE_BACKEND=db` nothing changes.
