import unittest
from types import SimpleNamespace
from oracle_incremental_storage import OracleIncrementalStorage
from incremental_publish import publish_delta

class Conflict(Exception):
    status = 412

class FakeOCI:
    def __init__(self): self.objects = {}
    def put_object(self, ns, bucket, name, data, if_none_match):
        assert if_none_match == '*'
        if name in self.objects: raise Conflict()
        self.objects[name] = data
    def get_object(self, ns, bucket, name):
        return SimpleNamespace(data=SimpleNamespace(content=self.objects[name]))

class Tests(unittest.TestCase):
    def setUp(self):
        self.client = FakeOCI()
        self.store = OracleIncrementalStorage(self.client, 'test', 'test')
        self.key = 'increments/v83/' + 'a'*64 + '.json'
    def test_roundtrip(self):
        self.store.put_immutable(self.key, b'abc')
        self.assertEqual(self.store.read(self.key), b'abc')
    def test_replay(self):
        self.store.put_immutable(self.key, b'abc')
        self.store.put_immutable(self.key, b'abc')
        self.assertEqual(len(self.client.objects), 1)
    def test_conflict(self):
        self.store.put_immutable(self.key, b'abc')
        with self.assertRaises(IOError): self.store.put_immutable(self.key, b'def')
        self.assertEqual(self.store.read(self.key), b'abc')
    def test_snapshot_protected(self):
        with self.assertRaises(ValueError): self.store.put_immutable('snapshots/darvas.db', b'abc')
    def test_publication(self):
        result = publish_delta(self.store, base_etag='old', target_etag='new', target_session='2026-12-11', records=[['AAA','2026-12-11',10,11,9,10,100]], records_before=0)
        self.assertEqual(len(self.client.objects), 2)
        self.assertEqual(result['records'], 1)
    def test_other_error(self):
        def fail(*a, **k): raise PermissionError('denied')
        self.client.put_object = fail
        with self.assertRaises(PermissionError): self.store.put_immutable(self.key, b'abc')

if __name__ == '__main__': unittest.main()
