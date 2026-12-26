# PilotCow Workspace · Batch 26

This is the full application source through migration 0049. It includes the earlier batches, the Batch 26 payroll, timer, quiz, transcript and course cover features, and the workspace redesign. The ZIP excludes live records, employee documents, uploaded files, signatures, local keys, and environment secrets.

## Update an existing Render service

1. Back up your persistent disk and database. Preserve the existing DJANGO_SECRET_KEY and all service environment variables. Changing the key can prevent access to encrypted records.
2. Extract the ZIP locally. Merge its contents at the repository root alongside manage.py. Review any differences from custom code in your repository before committing. Commit the extracted files to the branch linked to your existing service. Keep any custom Render settings.
3. Deploy the updated commit on your existing service with its existing disk mounted at /var/data. The supplied render.yaml has automatic deployment disabled. The build installs requirements and collects static assets. The supplied start command runs migrations automatically before starting Gunicorn.
4. Confirm the logs show successful migration through 0049. Check the dashboard, a previous invoice, a training assignment and an employee document using the correct account.

Avoid running the demo seed commands on a live database. Keep employee data and secrets out of GitHub.

## Local check with a new database

Use Python 3.12. Run these commands from the extracted folder on macOS or Linux.

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python manage.py migrate --noinput
python manage.py collectstatic --noinput
python manage.py check
python manage.py test log
python manage.py createsuperuser
python manage.py runserver 127.0.0.1:8000
```

Keep the generated .secret file private and preserve it for this database. Use a private local environment for testing.

## Notes

The bank balances use recorded statements. Marking an invoice sent records its status. Transcript retrieval depends on caption availability and network access from your server.
