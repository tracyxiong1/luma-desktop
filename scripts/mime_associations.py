"""Read-only MIME Apps lookup over the actual winning desktop entries.

Desktop-specific files only select defaults. Added/removed rules affect entries
at their own data directory or below; defaults can refer to any winning entry.
"""
from configparser import ConfigParser,Error as ConfigError
from pathlib import Path
import re

from desktop_catalog import data_roots,EntryError


def config_roots(environment):
    home=environment.get('XDG_CONFIG_HOME')or str(Path(environment.get('HOME')or Path.home())/'.config')
    return list(dict.fromkeys(Path(p)for p in [home,*(environment.get('XDG_CONFIG_DIRS')or'/etc/xdg').split(':')]if p and Path(p).is_absolute()))


class Associations:
    def __init__(self,entries,environment,is_a,*,overrides=None):
        self.entries=entries;self.is_a=is_a;self.nodes=[];self.errors=[]
        roots=data_roots(environment);self.levels={}
        for identifier,entry in entries.items():
            for level,root in enumerate(roots):
                if entry.path.is_relative_to(root/'applications'):self.levels[identifier]=level;break
        desktops=list(dict.fromkeys(value.lower()for value in environment.get('XDG_CURRENT_DESKTOP','').split(':')if re.fullmatch(r'[A-Za-z0-9_-]+',value)))
        for directory,level in [(p,-1)for p in config_roots(environment)]+[(p/'applications',i)for i,p in enumerate(roots)]:
            for filename in [*(d+'-mimeapps.list'for d in desktops),'mimeapps.list']:
                path=directory/filename;parser=ConfigParser(interpolation=None,delimiters=('=',),strict=True);parser.optionxform=str
                try:
                    if overrides is not None and path in overrides:data=overrides[path]
                    else:
                        with path.open('rb')as stream:data=stream.read(262145)
                    if len(data)>262144:raise EntryError('MIME association file exceeds 256 KiB')
                    parser.read_string(data.decode('utf-8'))
                    if parser.defaults():raise EntryError('MIME association defaults group is unsupported')
                except FileNotFoundError:pass
                except(OSError,UnicodeError,ConfigError,EntryError)as error:
                    self.errors.append(dict(path=str(path),error=str(error)));parser=ConfigParser(interpolation=None)
                self.nodes.append((level,filename=='mimeapps.list',parser))

    @staticmethod
    def ids(parser,section,mime):
        return list(dict.fromkeys(v for v in parser.get(section,mime,fallback='').split(';')if v))

    def associated(self,mime):
        result=[];blacklist=set()
        for level,generic,parser in self.nodes:
            if not generic:continue
            applicable=lambda identifier:identifier in self.entries and self.levels.get(identifier,-2)>=level
            for identifier in self.ids(parser,'Added Associations',mime):
                if applicable(identifier)and identifier not in blacklist and identifier not in result:result.append(identifier)
            for identifier in self.ids(parser,'Removed Associations',mime):
                if applicable(identifier):blacklist.add(identifier)
            if level>=0:
                own=[identifier for identifier in self.entries if self.levels.get(identifier)==level]
                for identifier in own:
                    if mime in self.entries[identifier].mime_types and identifier not in blacklist and identifier not in result:result.append(identifier)
                blacklist.update(own)
        return result

    def resolve(self,mime):
        types={t for entry in self.entries.values()for t in entry.mime_types}
        for _,_,parser in self.nodes:
            for section in parser.sections():types.update(parser[section])
        if len(types)>16384:raise EntryError('MIME association type count exceeds 16384')
        ancestors=[]if mime.startswith('x-scheme-handler/')else[t for t in types if t!=mime and self.is_a(mime,t)]
        if len(ancestors)>64:raise EntryError('MIME ancestry exceeds 64 associated types')
        hierarchy=[mime]
        while ancestors:
            # Place every strict subtype before its ancestors, including when
            # other unrelated parents appear between them lexicographically.
            leaves=sorted(t for t in ancestors if not any(other!=t and self.is_a(other,t)and not self.is_a(t,other)for other in ancestors))
            if not leaves:raise EntryError('The MIME inheritance relation contains a cycle')
            hierarchy.extend(leaves);ancestors=[t for t in ancestors if t not in leaves]
        results=[];default=None
        for content_type in hierarchy:
            associated=self.associated(content_type)
            if default is None:
                for _,_,parser in self.nodes:
                    default=next((identifier for identifier in self.ids(parser,'Default Applications',content_type)if identifier in associated),None)
                    if default is not None:break
                # Optional Open With handlers require an explicit default choice.
                if default is None:
                    default = next((identifier for identifier in associated
                                    if content_type not in self.entries[identifier].explicit_mime_types), None)
            results.extend(identifier for identifier in associated if identifier not in results)
        return results,default
