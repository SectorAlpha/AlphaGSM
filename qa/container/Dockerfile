# This image is built from the reviewed repository checkout, never a signed release claim.
FROM python:3.12-alpine
WORKDIR /opt/alphagsm
COPY requirements-runtime.txt .
RUN pip install --no-cache-dir -r requirements-runtime.txt
COPY alphagsm .
COPY src ./src
ENV PYTHONDONTWRITEBYTECODE=1
USER 65532:65532
ENTRYPOINT ["python", "/opt/alphagsm/alphagsm"]
CMD ["qa", "capabilities"]
