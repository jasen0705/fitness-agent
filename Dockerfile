FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 FITNESS_DATA_DIR=/data PORT=8080
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg ca-certificates && rm -rf /var/lib/apt/lists/*
COPY backend/pyproject.toml backend/pyproject.toml
COPY backend/fitness_agent backend/fitness_agent
RUN pip install --no-cache-dir -e ./backend && mkdir -p /data && chown 10001:10001 /data
COPY skills/agent skills/agent
COPY third_party/gymcoach third_party/gymcoach
USER 10001:10001
EXPOSE 8080
CMD ["python", "-m", "fitness_agent.cloud"]
