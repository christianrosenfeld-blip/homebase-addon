ARG BUILD_FROM
FROM $BUILD_FROM
RUN apk add --no-cache python3
COPY run.py /run.py
# Direkt starten statt über s6: so kommt die Umgebung des Supervisors sicher an
ENTRYPOINT ["python3", "-u", "/run.py"]
