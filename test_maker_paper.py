import unittest
import tempfile
import os
import time
from ws_observer import MakerPaper

class MakerTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.path=os.path.join(self.tmp.name,'maker.db')
        self.m=MakerPaper(self.path)
    def tearDown(self):
        self.tmp.cleanup()
    def test_partial_restore_once(self):
        self.m.orders['e']=dict(start=0,cost=18,legs={'a':dict(price=.3,ahead=0,filled=10)})
        self.m.persist()
        m=MakerPaper(self.path)
        self.assertAlmostEqual(m.exposure,3)
        self.assertEqual(len(m.partial_lots),1)
        self.assertFalse(m.orders)
        self.assertAlmostEqual(MakerPaper(self.path).exposure,3)
    def test_exit_depth(self):
        self.m.retain_partial(dict(legs={'a':dict(price=.4,filled=10)}))
        self.m.levels['a']={.3:5,.2:5}
        self.m.book_stamps['a']=time.monotonic()
        s=self.m.exit_mark()
        self.assertAlmostEqual(s['exit_gross_value'],2.5)
        self.assertAlmostEqual(s['exit_gross_pnl'],-1.5)
        self.m.levels['a']={.3:5}
        self.assertAlmostEqual(self.m.exit_mark()['exit_unpriced_cost'],4)
    def test_empty_book_invalidates_depth(self):
        self.m.levels['a']={.3:10}
        self.m.books['a']=(.3,10,time.monotonic())
        self.m.tick(dict(event_type='book',asset_id='a',timestamp=time.time()*1000,bids=[]),{},time.monotonic())
        self.assertNotIn('a',self.m.levels)
    def test_queue_and_expiry(self):
        now=time.monotonic()
        self.m.orders['e']=dict(start=now-1,cost=18,legs={'a':dict(price=.3,ahead=5,filled=0),'b':dict(price=.6,ahead=0,filled=0)})
        self.m.tick(dict(event_type='last_trade_price',asset_id='a',timestamp=time.time()*1000,side='SELL',price=.3,size=8),{},now)
        self.assertEqual(self.m.orders['e']['legs']['a']['filled'],3)
        self.m.tick({}, {}, now+31)
        self.assertAlmostEqual(self.m.exposure,.9)
        self.assertEqual(self.m.stats['partial'],1)
        self.assertFalse(self.m.orders)

if __name__=='__main__':
    unittest.main()
