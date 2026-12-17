# PostgreSQL 17 + Patroni (etcd3 DCS). Lab image for the level-2 trial; not used by SensBee itself.
FROM postgres:17
RUN apt-get update && apt-get install -y --no-install-recommends python3-venv curl && rm -rf /var/lib/apt/lists/* \
 && python3 -m venv /opt/patroni && /opt/patroni/bin/pip install --no-cache-dir 'patroni[etcd3]==4.0.4' psycopg2-binary==2.9.10
COPY patroni.yml /etc/patroni.yml
COPY writer.py /opt/writer.py
USER postgres
ENTRYPOINT []
CMD ["/opt/patroni/bin/patroni", "/etc/patroni.yml"]
