FROM docker.io/library/python:3.13-slim
WORKDIR /app
COPY server.py index.html /app/
USER 65534:65534
ENV PYTHONUNBUFFERED=1
CMD ["python3", "/app/server.py"]
