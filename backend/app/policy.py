"""Request-local evidence and scheduling rules. Model decisions cannot mint evidence."""
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from .store import DomainError, instant


class TurnPolicy:
    def __init__(self, store, cid, rid, cards, zone, read_only=False):
        self.store, self.cid, self.rid = store, cid, rid
        self.zone, self.read_only = ZoneInfo(zone), read_only
        self.confirm_writes = False
        self.seen = {e['id']: e['version'] for e in cards}
        self.pages = {}
        self.owned = set()

    def search(self, args):
        result = self.store.search(**args)
        key = tuple(args.get(k) for k in ('start_at','end_at','keyword','participant'))
        pages = self.pages.setdefault(key, {})
        for offset, event in enumerate(result['events'], args['cursor']):
            self.seen[event['id']] = event['version']
            pages[offset] = (event['id'], event['version'])
        return result

    def authorize(self, name, args):
        if self.read_only:
            raise DomainError('read_only','当前请求仅允许查询，不能准备或执行写入')
        if name == 'commit_change':
            if args['operation_id'] not in self.owned:
                raise DomainError('foreign_operation','只能提交本轮刚准备的操作')
            return
        targets = args.get('targets', [])
        if any(self.seen.get(t['id']) != t['version'] for t in targets):
            raise DomainError('unseen_target','请重新检索目标和当前版本')
        if args.get('action') == 'delete_many':
            wanted = {(t['id'], t['version']) for t in targets}
            for key, pages in self.pages.items():
                # Re-read the full filtered set to catch missing pages and changed versions.
                if set(pages.values()) != wanted:
                    continue
                rows = []
                while len(rows) <= 200:
                    page = self.store.search(*key, cursor=len(rows))
                    rows.extend((e['id'], e['version']) for e in page['events'])
                    if not page['has_more']:
                        if set(rows) == wanted and rows == [pages.get(i) for i in range(len(rows))]:
                            return
                        break
            raise DomainError('incomplete_batch','请在本轮用同一查询条件读完所有页，再提交完整目标集合')

    def propose(self, targets, first_day, last_day, start_hour, end_hour, limit):
        first, last = date.fromisoformat(first_day), date.fromisoformat(last_day)
        if len(targets) != 1 or not 0 <= (last-first).days <= 30 or start_hour >= end_hour:
            raise ValueError('请选择一条原日程和31天内的有效时间范围')
        old = self.store.get(targets[0]['id'])
        duration = datetime.fromisoformat(old['end_at']) - datetime.fromisoformat(old['start_at'])
        days = []
        with self.store.db() as db:
            for offset in range((last-first).days+1):
                day = datetime.combine(first+timedelta(days=offset), time(), self.zone)
                cursor, end = day+timedelta(hours=start_hour), day+timedelta(hours=end_hour)
                slots = []
                while cursor+duration <= end and len(slots)<limit:
                    slot = dict(start_at=instant(cursor.isoformat()), end_at=instant((cursor+duration).isoformat()))
                    if (slot['start_at'] > self.store.clock().isoformat() and slot['start_at'] != old['start_at']
                            and not self.store.conflicts(db,dict(id=old['id'],**slot))):
                        slots.append(slot)
                    cursor += timedelta(minutes=30)
                days.append(slots)
        options = [slots[i] for i in range(limit) for slots in days if len(slots)>i][:limit]
        if not options:
            raise DomainError('no_slots','没有可用时间，请协商放宽范围')
        return self.store.prepare(self.cid,self.rid,'update',targets,options=options)
