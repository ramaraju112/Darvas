"""Immutable OCI adapter for incremental publication; no snapshot writes."""
import re

class OracleIncrementalStorage:
    def __init__(self, client, namespace, bucket):
        self.client, self.namespace, self.bucket = client, namespace, bucket

    @staticmethod
    def _validate(name):
        if not re.fullmatch(r'increments/v83/[0-9a-f]{64}(?:\.manifest)?\.json', name):
            raise ValueError('Invalid incremental object name')

    def read(self, name):
        self._validate(name)
        response = self.client.get_object(self.namespace, self.bucket, name)
        return response.data.content

    def put_immutable(self, name, data):
        self._validate(name)
        if not isinstance(data, bytes) or len(data) > 32000000:
            raise ValueError('Invalid payload')
        try:
            self.client.put_object(self.namespace, self.bucket, name, data, if_none_match='*')
        except Exception as exc:
            if getattr(exc, 'status', None) != 412:
                raise
        if self.read(name) != data:
            raise IOError('Immutable object mismatch')
