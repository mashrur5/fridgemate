# KUMA evaluation image for Fridgemate (EECS 3311 Stage 3).
# Changed from the course template: Ubuntu 24.04 (noble) for Python 3.12, which Fridgemate needs, and a
# second virtual environment with the Fridgemate agent that the Java bridge (my-agent.jar) starts.
FROM eclipse-temurin:17-jre-noble
RUN apt-get update && apt-get install -y --no-install-recommends python3-venv \
    && rm -rf /var/lib/apt/lists/*

# KUMA runner (unchanged from the template)
RUN python3 -m venv /opt/runner
ENV PATH="/opt/runner/bin:${PATH}"
WORKDIR /lesson
RUN python -m pip install --no-cache-dir "kuma-defuzex[otlp]==0.3.10"

# Fridgemate agent (staged into ./fridgemate by kuma/build.ps1 or kuma/build.sh)
RUN python3 -m venv /opt/fridgemate-venv
COPY fridgemate /opt/fridgemate
RUN /opt/fridgemate-venv/bin/pip install --no-cache-dir "/opt/fridgemate[eval]"
ENV FRIDGEMATE_PYTHON=/opt/fridgemate-venv/bin/python FRIDGEMATE_HOME=/opt/fridgemate

COPY evaluate.py preflight.py java_session.py local_model.py ./
COPY requirement.md my-agent.jar /workspace/
ENV OTEL_TRACES_EXPORTER=otlp OTEL_METRICS_EXPORTER=none OTEL_LOGS_EXPORTER=none
ENV PYTHONUNBUFFERED=1
CMD ["python", "evaluate.py"]
