FROM mcr.microsoft.com/playwright/python:v1.49.0-jammy
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
ENV PORT=8000
CMD ["sh", "-c", "gunicorn -b 0.0.0.0:${PORT} -w 1 --threads 8 --timeout 0 app:app"]
