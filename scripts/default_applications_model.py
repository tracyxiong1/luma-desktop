"""Default application preferences without file contents or launch authority.

Use in a disposable process: GIO's MIME cache belongs to its original XDG
configuration. GUI selection and filesystem I/O stay in separate processes.
"""
import ctypes as C
import re

from application_content import entry_plan
from content_handlers import Gio,resolve
from desktop_catalog import EntryError,scan_catalog
from mime_associations import Associations
from mime_preferences import clear_default, read_preferences, save

MIME=re.compile(r'[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]*/[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]*')
MAX_TYPES=16384
WEB_LINKS = 'web-links'
WEB_SCHEMES = ('http', 'https')
MAILTO = 'x-scheme-handler/mailto'


def valid_type(value):return isinstance(value,str)and len(value)<=256 and MIME.fullmatch(value)is not None


class GList(C.Structure):pass
GList._fields_=[('data',C.c_void_p),('next',C.POINTER(GList)),('prev',C.POINTER(GList))]


class MimeDatabase(Gio):
    def __init__(self):
        super().__init__()
        self.registered=self.bind(self.gio,'g_content_types_get_registered',C.POINTER(GList),[])
        self.description=self.bind(self.gio,'g_content_type_get_description',C.c_void_p,[C.c_char_p])
        self.free_list=self.bind(self.glib,'g_list_free_full',None,[C.POINTER(GList),C.c_void_p])

    def types(self):
        head=self.registered();node=head;result=set()
        try:
            while node:
                value=C.string_at(node.contents.data).decode('utf-8')
                mime=self.allocated(self.mime(value.encode()))
                if valid_type(mime):result.add(mime)
                if len(result)>MAX_TYPES:raise EntryError('The MIME database contains too many file types')
                node=node.contents.next
        finally:self.free_list(head,C.cast(self.free,C.c_void_p))
        return result

    def label(self,mime):return self.allocated(self.description(mime.encode()))[:256]


def preference_snapshot(environment):
    try:
        preferences, snapshot = read_preferences(environment)
        overrides = set(preferences['Default Applications']) if preferences.has_section('Default Applications') else set()
        return snapshot, '', overrides
    except Exception as error:
        return None, str(error)[:256], set()


def catalog(environment):
    gio=MimeDatabase();entries,errors=scan_catalog(environment,for_handlers=True)
    associations=Associations(entries,environment,gio.is_a)
    types=gio.types()
    types.add(MAILTO)
    types.update(t for entry in entries.values()for t in entry.mime_types if valid_type(t))
    for _,_,parser in associations.nodes:
        for section in parser.sections():types.update(t for t in parser[section]if valid_type(t))
    if len(types)>MAX_TYPES:raise EntryError('The application catalog contains too many file types')
    rows = [
        dict(mime_type=WEB_LINKS, label='Web links (HTTP and HTTPS)', grouped=True),
        dict(mime_type=MAILTO, label='Email links (mailto)', grouped=True),
    ]
    rows.extend(dict(mime_type=t, label=gio.label(t)) for t in sorted(types - {MAILTO}))
    return dict(status='ready',types=rows,catalog_errors=errors,association_errors=associations.errors,runtime=gio.runtime())


def describe(mime,environment):
    if mime != WEB_LINKS and not valid_type(mime):raise EntryError('Choose a valid file or link type')
    before,error,overrides=preference_snapshot(environment)
    if mime == WEB_LINKS:
        results = [resolve(dict(uri=f'{scheme}://example.invalid/'), environment) for scheme in WEB_SCHEMES]
    elif mime == MAILTO:
        results = [resolve(dict(uri='mailto:recipient@example.invalid'), environment)]
    else:
        results = [resolve(dict(mime_type=mime), environment)]
    result = results[0]
    candidates = {row['desktop_id'] for row in result['handlers']}
    for item in results[1:]:
        candidates.intersection_update(row['desktop_id'] for row in item['handlers'])
    defaults = {item['default'] or item['unavailable_default'] for item in results}
    mixed = len(defaults) > 1
    entries,_=scan_catalog(environment,for_handlers=True);handlers=[]
    for row in result['handlers']:
        entry=entries.get(row['desktop_id'])
        if entry is None or entry.desktop_id not in candidates:continue
        try:fingerprint,_,_=entry_plan(entry,environment,check_interpreter=True)
        except EntryError:continue
        handlers.append(dict(desktop_id=entry.desktop_id,name=entry.name,entry_fingerprint=fingerprint))
    after,after_error,_=preference_snapshot(environment)
    if before!=after or error!=after_error:raise EntryError('Preferences changed while reading. Reload this page.')
    default=result['default']
    if mixed or default not in {r['desktop_id']for r in handlers}:default=None
    mime_types = [item['mime_type'] for item in results]
    return dict(status='ready',mime_type=mime,handlers=handlers,default=default,
        mime_types=mime_types, mixed_defaults=mixed, has_override=not overrides.isdisjoint(mime_types),
        unavailable_default=None if mixed else result['unavailable_default'],snapshot=after,preference_error=error,
        association_errors=result['association_errors'],catalog_errors=result['catalog_errors'])


def change(request,environment):
    mime=request['mime_type']
    current=describe(mime,environment)
    match=next((row for row in current['handlers']if row['desktop_id']==request['desktop_id']and row['entry_fingerprint']==request['entry_fingerprint']),None)
    if match is None:raise EntryError('The selected application changed or is no longer available. Reload this page.')
    entries,_=scan_catalog(environment,for_handlers=True)
    entry=entries.get(request['desktop_id'])
    if entry is None or entry_plan(entry,environment,check_interpreter=True)[0]!=request['entry_fingerprint']:
        raise EntryError('The selected application changed. Reload this page.')
    return save(environment,request['snapshot'],current['mime_types'],entry.desktop_id,entries,Gio().is_a)


def clear_override(request, environment):
    mime = request['mime_type']
    current = describe(mime, environment)
    cleared = clear_default(environment, request['snapshot'], current['mime_types'])
    updated = describe(mime, environment)
    if updated['snapshot'] != cleared['snapshot']:
        raise EntryError('The default override was cleared. Preferences then changed. Reload this page.')
    return dict(updated, status='cleared')


def handle(request,environment):
    if not isinstance(request,dict):raise EntryError('A preference request is required')
    command=request.get('command')
    fields={'catalog':{'command'},'describe':{'command','mime_type'},
        'save':{'command','mime_type','desktop_id','entry_fingerprint','snapshot'},
        'clear':{'command','mime_type','snapshot'}}
    if command not in fields or set(request)!=fields[command]:raise EntryError('Invalid default application request')
    if command=='catalog':return catalog(environment)
    if command=='describe':return describe(request['mime_type'],environment)
    if command=='clear':return clear_override(request,environment)
    return change(request,environment)
