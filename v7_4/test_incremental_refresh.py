import unittest, sqlite3, json, hashlib
from incremental_refresh import apply_delta

class DeltaTests(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.executescript("""CREATE TABLE bars(symbol TEXT,day TEXT,open REAL,high REAL,low REAL,close REAL,volume REAL,PRIMARY KEY(symbol,day));
        CREATE TABLE market_universe(symbol TEXT,active INT,eligible INT);
        INSERT INTO market_universe VALUES('AAA',1,1);
        CREATE TABLE screen_cache(symbol TEXT,payload TEXT);
        INSERT INTO screen_cache VALUES('AAA','old');
        CREATE TABLE notes(symbol TEXT,text TEXT);
        INSERT INTO notes VALUES('AAA','keep');
        CREATE TABLE market_snapshot_identity(id INTEGER PRIMARY KEY,etag TEXT);
        INSERT INTO market_snapshot_identity VALUES(1,'base');""")
        self.doc=dict(schema_version=1,base_etag='base',target_etag='next',target_session='2026-12-11',records_before=0,records_after=1,records=[['AAA','2026-12-11',10,11,9,10,100]])
    def apply(self):
        p=json.dumps(self.doc).encode()
        return apply_delta(self.db,p,hashlib.sha256(p).hexdigest(),'base','next')
    def test_success_and_replay(self):
        self.assertEqual(self.apply(),'applied')
        self.assertEqual(self.apply(),'already_applied')
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM bars').fetchone()[0],1)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM screen_cache').fetchone()[0],0)
        self.assertEqual(self.db.execute('SELECT text FROM notes').fetchone()[0],'keep')
    def test_invalid_symbol(self):
        self.doc['records'][0][0]='BBB'
        with self.assertRaises(ValueError): self.apply()
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM bars').fetchone()[0],0)
    def test_rollback(self):
        self.db.execute("CREATE TRIGGER reject_cache BEFORE DELETE ON screen_cache BEGIN SELECT RAISE(ABORT,'failure'); END")
        self.db.commit()
        with self.assertRaises(sqlite3.IntegrityError): self.apply()
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM bars').fetchone()[0],0)
        self.assertEqual(self.db.execute('SELECT etag FROM market_snapshot_identity').fetchone()[0],'base')
    def test_wrong_base(self):
        self.db.execute("UPDATE market_snapshot_identity SET etag='other'"); self.db.commit()
        with self.assertRaises(ValueError): self.apply()
    def test_bad_digest(self):
        with self.assertRaises(ValueError): apply_delta(self.db,b'{}','wrong','base','next')
    def test_duplicate(self):
        self.doc['records']*=2
        with self.assertRaises(ValueError): self.apply()
    def test_bad_price(self):
        self.doc['records'][0][3]=1
        with self.assertRaises(ValueError): self.apply()
if __name__=='__main__': unittest.main()
