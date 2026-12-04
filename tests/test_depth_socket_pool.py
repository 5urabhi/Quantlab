import unittest
from workstation_api.depth_socket_pool import SocketPool,stable_groups,signature


def rows(ids):
    return [{"security_id":str(i),"identity":"NSE_FNO:"+str(i),
             "side":"CE" if i%2 else "PE","expiry":"2026-12-29",
             "strike":63000+i,"lot_size":30,"coverage_role":"core" if i<120 else "rotating"}
            for i in ids]


class FakeThread:
    def __init__(self,*,target,args,daemon,name):
        self.args=args
        self.live=False
        self.started=0
    def start(self):
        self.live=True
        self.started+=1
    def is_alive(self):
        return self.live
    def join(self,timeout=None):
        self.live=False


class DepthPoolTests(unittest.TestCase):
    def test_four_bounded_unique_slots_and_stable_core(self):
        initial=stable_groups(rows(range(200)))
        later=stable_groups(rows(list(range(120))+list(range(200,280))),initial)
        self.assertEqual([len(x) for x in later],[50]*4)
        self.assertEqual(len({r["identity"] for g in later for r in g}),200)
        self.assertEqual([signature(initial[i])==signature(later[i]) for i in range(4)],
                         [True,True,False,False])
        self.assertEqual({r["socket_index"] for r in later[2]},{2})

    def test_order_and_cadence_changes_are_not_new_subscriptions(self):
        pool=SocketPool(lambda *args:None,thread_factory=FakeThread)
        selected=rows(range(200))
        pool.update(selected)
        pool.advance()
        before=dict(pool.workers)
        self.assertEqual(pool.update([dict(r,ltp=300,priority_depth=True)
                                      for r in reversed(selected)]),set())
        pool.advance()
        self.assertEqual(pool.workers,before)
        self.assertTrue(all(r["ltp"]==300 for g in pool.groups for r in g))
        pool.close()

    def test_rotation_waits_for_old_readers_only(self):
        pool=SocketPool(lambda *args:None,thread_factory=FakeThread)
        pool.update(rows(range(200)))
        pool.advance()
        old=dict(pool.workers)
        self.assertEqual(pool.update(rows(list(range(120))+list(range(200,280)))),{2,3})
        self.assertFalse(old[0][0].is_set())
        self.assertFalse(old[1][0].is_set())
        self.assertTrue(old[2][0].is_set())
        self.assertTrue(old[3][0].is_set())
        pool.advance()
        self.assertEqual(pool.workers,old)
        old[2][1].live=False
        pool.advance()
        self.assertEqual(pool.workers,old)
        old[3][1].live=False
        pool.advance()
        self.assertEqual(pool.workers[0],old[0])
        self.assertEqual(pool.workers[1],old[1])
        self.assertNotEqual(pool.workers[2],old[2])
        self.assertNotEqual(pool.workers[3],old[3])
        self.assertTrue(all(t.is_alive() for _,t in pool.workers.values()))
        pool.close()

    def test_unexpected_dead_worker_restarts_only_itself(self):
        pool=SocketPool(lambda *args:None,thread_factory=FakeThread)
        pool.update(rows(range(200)));pool.advance()
        old=dict(pool.workers)
        old[1][1].live=False
        pool.advance()
        self.assertNotEqual(pool.workers[1],old[1])
        self.assertTrue(all(pool.workers[i]==old[i] for i in (0,2,3)))
        pool.close()

    def test_exact_contract_term_changes_require_rotation(self):
        pool=SocketPool(lambda *args:None,thread_factory=FakeThread)
        selected=rows(range(60))
        pool.update(selected);pool.advance()
        selected[0]["expiry"]="2027-01-25"
        self.assertEqual(pool.update(selected),{0})
        pool.close()

    def test_sparse_slots_are_not_relabelled(self):
        initial=stable_groups(rows(range(200)))
        groups=stable_groups(rows(range(150,200)),initial)
        self.assertEqual([len(g) for g in groups],[0,0,0,50])
        self.assertTrue(all(r["socket_index"]==3 for r in groups[3]))

    def test_invalid_requests_rejected(self):
        for bad in (rows(range(201)),rows([1,1])):
            with self.assertRaises(ValueError):
                stable_groups(bad)

    def test_close_retires_all_workers(self):
        pool=SocketPool(lambda *args:None,thread_factory=FakeThread)
        pool.update(rows(range(200)));pool.advance()
        old=dict(pool.workers)
        pool.close();pool.advance()
        self.assertEqual(pool.workers,{})
        self.assertTrue(all(e.is_set() and not t.is_alive() for e,t in old.values()))
        with self.assertRaises(RuntimeError):
            pool.update(rows([1]))
