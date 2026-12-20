FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir --disable-pip-version-check -r requirements.txt
COPY main.py .
COPY sno ./sno
CMD ["python", "-B", "-u", "main.py"]
