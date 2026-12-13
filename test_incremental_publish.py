import unittest
from incremental_publish import publish_delta
from incremental_refresh import apply_delta
import sqlite3

class MemoryStorage:
    def __init__(self): self.objects = {}
    def put_immutable(self, key, data):
        if key in self.objects and self.objects[key] != data: raise IOError('Conflict')
        self.objects[key] = data
    def read(self, key): return self.objects[key]

class PublicationTests(unittest.TestCase):
    def setUp(self):
        self.storage = MemoryStorage()
        self.args = dict(base_etag='old',target_etag='new',target_session='2026-12-11',records=[['AAA','2026-12-11',10,11,9,10,100]],records_before=0)
    def publish(self): return publish_delta(self.storage, **self.args)
    def test_roundtrip(self):
        m=self.publish()
        with sqlite3.connect(':memory:') as db:
            db.executescript("CREATE TABLE bars(symbol,day,open,high,low,close,volume,PRIMARY KEY(symbol,day)); CREATE TABLE market_universe(symbol,active,eligible); INSERT INTO market_universe VALUES ('AAA',1,1); CREATE TABLE screen_cache(symbol); CREATE TABLE market_snapshot_identity(id INTEGER PRIMARY KEY,etag); INSERT INTO market_snapshot_identity VALUES(1,'old');")
            self.assertEqual(apply_delta(db,self.storage.read(m['object']),m['sha256'],'old','new'),'applied')
            self.assertEqual(db.execute('SELECT COUNT(*) FROM bars').fetchone()[0],1)
    def test_replay(self):
        self.assertEqual(self.publish(),self.publish()); self.assertEqual(len(self.storage.objects),2)
    def test_corrupt_read(self):
        self.storage.read=lambda key:b'corrupt'
        with self.assertRaises(IOError): self.publish()
        self.assertEqual(len(self.storage.objects),1)
    def test_duplicate(self):
        self.args['records']*=2
        with self.assertRaises(ValueError): self.publish()
        self.assertFalse(self.storage.objects)
    def test_invalid_price(self):
        self.args['records'][0][2]=-1
        with self.assertRaises(ValueError): self.publish()
        self.assertFalse(self.storage.objects)
    def test_identity(self):
        self.args['target_etag']='old'
        with self.assertRaises(ValueError): self.publish()
        self.assertFalse(self.storage.objects)
if __name__=='__main__': unittest.main()
