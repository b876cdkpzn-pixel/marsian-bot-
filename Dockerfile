FROM python:3.12-slim
WORKDIR /app
COPY bundle.zip .
RUN python -c "import zipfile; zipfile.ZipFile('bundle.zip').extractall('.')"
WORKDIR /app/shopbot
RUN pip install --no-cache-dir -r requirements.txt
CMD ["python", "app.py"]
