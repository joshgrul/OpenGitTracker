FROM python:3.12-slim

WORKDIR /app
RUN mkdir /data && chown 10001:10001 /data
COPY opengittracker/ ./opengittracker/

ENV HOST=0.0.0.0 PORT=3000 TRACKER_STATE_FILE=/data/deliveries.sqlite3 PYTHONDONTWRITEBYTECODE=1
USER 10001:10001
EXPOSE 3000
VOLUME ["/data"]
CMD ["python", "-m", "opengittracker"]
