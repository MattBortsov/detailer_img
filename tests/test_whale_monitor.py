import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from car_wrap.whales import main as monitor

WALLET={'label':'A','address':'0x'+'1'*40}

def fill(start='0',qty='2',side='B',tid=1,stamp=1000,px='100'):
    return {'coin':'ETH','dir':'Open Long','startPosition':start,'sz':qty,'side':side,
            'tid':tid,'time':stamp,'hash':'0xabc','px':px}

class MonitorTests(unittest.TestCase):
    def test_health_requires_recent_api_and_delivery(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            self.assertFalse(monitor.health_check(root))
            db=monitor.connect_db(root/'state.sqlite3')
            now=int(time.time()*1000)
            db.execute("INSERT INTO meta VALUES ('last_success',?)",(str(now),));db.commit()
            self.assertTrue(monitor.health_check(root))
            db.execute('INSERT INTO outbox(text,created_ms) VALUES (?,?)',('pending',now-301000));db.commit()
            self.assertFalse(monitor.health_check(root))
            db.execute('UPDATE outbox SET sent_ms=?',(now,))
            db.execute("UPDATE meta SET value=? WHERE key='last_success'",(str(now-181000),));db.commit()
            self.assertFalse(monitor.health_check(root))
            db.close()

    def test_position_lifecycle(self):
        cases=[(fill(),['open']), (fill('2','1'),['increase']),
               (fill('2','1','A'),['reduce']), (fill('2','2','A'),['close']),
               (fill('-2','1','A'),['increase']), (fill('-2','2','B'),['close']),
               (fill('2','3','A'),['close','open'])]
        for value,expected in cases:
            with self.subTest(value=value):
                self.assertEqual([x['action'] for x in monitor.transitions(value)],expected)
        reversed_events=monitor.transitions(fill('2','3','A'))
        self.assertEqual([x['side'] for x in reversed_events],['LONG','SHORT'])
        self.assertEqual([x['qty'] for x in reversed_events],['2','1'])

    def test_spot_ignored(self):
        value=fill();value.update(coin='@107',dir='Buy')
        self.assertEqual(monitor.transitions(value),[])

    def test_restart_duplicates_and_price_change(self):
        with tempfile.TemporaryDirectory() as directory:
            db=monitor.connect_db(Path(directory)/'state.db')
            with patch.object(monitor,'fetch_fills',return_value=[]):
                self.assertEqual(monitor.collect(db,WALLET,900),0)
            sample=fill(stamp=1000)
            with patch.object(monitor,'fetch_fills',return_value=[sample]):
                self.assertEqual(monitor.collect(db,WALLET,1100),1)
                self.assertEqual(monitor.collect(db,WALLET,1200),0)
            db.close()
            db=monitor.connect_db(Path(directory)/'state.db')
            # Same execution, different mark/valuation cannot create an extra alert.
            with patch.object(monitor,'fetch_fills',return_value=[dict(sample,px='120')]):
                self.assertEqual(monitor.collect(db,WALLET,1300),0)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM outbox').fetchone()[0],1)
            db.close()

    def test_roundtrip_between_polls_is_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            db=monitor.connect_db(Path(directory)/'state.db')
            db.execute('INSERT INTO cursors VALUES (?,?,?)',(WALLET['address'],900,900));db.commit()
            with patch.object(monitor,'fetch_fills',return_value=[fill(stamp=1000),fill('2','2','A',tid=2,stamp=1010)]):
                self.assertEqual(monitor.collect(db,WALLET,1100),2)
            texts=[x[0] for x in db.execute('SELECT text FROM outbox ORDER BY id')]
            self.assertIn('ОТКРЫЛ',texts[0]);self.assertIn('ЗАКРЫЛ',texts[1])
            db.close()

    def test_failed_fetch_does_not_advance_cursor(self):
        with tempfile.TemporaryDirectory() as directory:
            db=monitor.connect_db(Path(directory)/'state.db')
            db.execute('INSERT INTO cursors VALUES (?,?,?)',(WALLET['address'],900,900));db.commit()
            with patch.object(monitor,'fetch_fills',side_effect=monitor.RequestFailed('offline')):
                with self.assertRaises(monitor.RequestFailed):monitor.collect(db,WALLET,1100)
            self.assertEqual(db.execute('SELECT checked_ms FROM cursors').fetchone()[0],900)
            db.close()

    def test_slices_group_and_delivery_retries(self):
        events=monitor.transitions(fill())+monitor.transitions(fill('2','3',tid=2,stamp=1010,px='110'))
        # Opens and increases stay distinct; same-type slices are combined.
        events+=monitor.transitions(fill('5','1',tid=3,stamp=1020,px='120'))
        texts=monitor.messages(WALLET,events)
        self.assertEqual(len(texts),2)
        self.assertIn('2 → 6',texts[1])
        self.assertIn('исполнений: 2',texts[1])
        with tempfile.TemporaryDirectory() as directory:
            db=monitor.connect_db(Path(directory)/'state.db')
            db.execute('INSERT INTO outbox(text,created_ms) VALUES (?,?)',('test',1000));db.commit()
            with patch.object(monitor,'post',side_effect=monitor.RequestFailed('HTTP status 429',60)):
                monitor.deliver(db,'redacted','123')
            row=db.execute('SELECT sent_ms,attempts,retry_at FROM outbox').fetchone()
            self.assertIsNone(row[0]);self.assertEqual(row[1],1);self.assertGreater(row[2],0)
            db.execute('UPDATE outbox SET retry_at=0');db.commit()
            with patch.object(monitor,'post',return_value={'ok':True,'result':{'message_id':7}}),patch.object(monitor.time,'sleep'):
                monitor.deliver(db,'redacted','123')
            self.assertEqual(db.execute('SELECT telegram_id FROM outbox').fetchone()[0],7)
            db.close()

if __name__=='__main__':unittest.main()
