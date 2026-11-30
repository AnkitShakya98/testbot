FROM --platform=linux/amd64 python:3.13-slim-bookworm

WORKDIR /app

COPY protected/ /app/

CMD ["python", "-c", "import pythonscript; print('Protected module imported successfully')"]
