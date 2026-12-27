# PilotCow Batch 27

This archive contains the complete application source. It excludes runtime secrets, private uploads, databases and backups.

## Updating from Batch 26

Keep the existing runtime secrets and persistent data disk. Back up the database before deploying. The Render startup script applies migration 0050_subscription_cycles automatically. For a local installation, install requirements.txt and run `python manage.py migrate` before starting the app.

The subscriptions page now lists saved plans across reporting months. The month filters unpaid renewal events. Payments linked to a subscription count toward their posting month. The next due date can be edited without rewriting past expenses. PHP cost estimates use available exchange rates and display the reporting month or payment date used.

Batch 27 also includes the workspace, priorities, client tabs, training assignment and bank card layout changes.
