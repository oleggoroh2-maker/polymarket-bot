import unittest
from arbitrage_engine_v1 import evaluate

def book(*levels):
    return {"asks":[{"price":str(p),"size":str(s)} for p,s in levels]}

class ArbitrageTests(unittest.TestCase):
    def test_profitable(self):
        r=evaluate(book((.4,100)),book((.5,100)))
        self.assertAlmostEqual(r["estimated_profit"],5)
        self.assertAlmostEqual(r["shares"],100)
    def test_no_edge(self):
        self.assertIsNone(evaluate(book((.5,100)),book((.5,100))))
    def test_insufficient_depth(self):
        self.assertIsNone(evaluate(book((.4,10)),book((.5,100))))
    def test_depth_cutoff(self):
        r=evaluate(book((.8,100),(.4,100)),book((.5,200)))
        self.assertAlmostEqual(r["shares"],100)
    def test_empty(self):
        self.assertIsNone(evaluate(book(),book((.5,100))))

if __name__=="__main__":
    unittest.main()
