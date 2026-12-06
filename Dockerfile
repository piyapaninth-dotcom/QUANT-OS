FROM python:3.12-slim
WORKDIR /app
COPY pyproject.toml ./
COPY tradeplat ./tradeplat
COPY config ./config
RUN pip install --no-cache-dir ".[postgres]"
RUN useradd -m app
USER app
EXPOSE 8000
CMD ["uvicorn", "tradeplat.api.main:app", "--host", "0.0.0.0", "--port", "8000"]
