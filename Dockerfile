FROM python:3.13-slim

WORKDIR /app

COPY pyproject.toml README.md ./
COPY src ./src
COPY db ./db

RUN pip install --no-cache-dir -e .

EXPOSE 8080

CMD ["uvicorn", "gatehouse.main:app", "--host", "0.0.0.0", "--port", "8080"]
