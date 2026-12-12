set -eu
test "$PILOTCOW_RENDER" = 1
mountpoint -q /var/data || { echo "Persistent disk missing"; exit 1; }
umask 077
python manage.py migrate --noinput
exec gunicorn pilot.wsgi:application --workers 1 --threads 4 --bind "0.0.0.0:$PORT"
