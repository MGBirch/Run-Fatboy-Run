FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && install -d -o 1000 -g 1000 /data

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY server.py planner.py race_profiles.py race_forecast.py marathon.py marathon_goal.py marathon_quality.py easy_pace.py intervals.py garmin.py completion.py run_review.py pace_insights.py garmin_check.py ./
COPY public/ ./public/
USER 1000:1000
EXPOSE 8080
CMD ["python", "server.py", "--host", "0.0.0.0", "--port", "8080", "--database", "/data/fitness.sqlite"]
