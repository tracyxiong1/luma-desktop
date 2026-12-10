"""Read-only SaveFiles proposals, reviewed before returning ordered locations.

No files are reserved or created. The caller must still handle a destination
created after the response; the portal cannot grant exclusive future paths.
"""
import os
import stat

from file_names import fit_name_suffix


def identity(info):
    return dict(dev=info.st_dev,ino=info.st_ino,mode=info.st_mode,size=info.st_size,
        mtime=info.st_mtime_ns,ctime=info.st_ctime_ns)


def check_directory_identity(target, expected):
    # The directory can gain or lose children while its listing is open.
    if not isinstance(expected, dict) or any(target[key] != expected.get(key) for key in ('dev', 'ino')):
        raise ValueError('The selected folder changed. Refresh and choose it again.')


def names(values):
    if not isinstance(values,list)or not 1<=len(values)<=64:
        raise ValueError('Choose between one and 64 file names.')
    for value in values:
        if (not isinstance(value,str)or not value or value in ('.','..')
                or '/'in value or '\0'in value or len(os.fsencode(value))>255):
            raise ValueError('Each save name must be a local file name of at most 255 bytes, without a path.')
    return values


def unique_name(original,number,limit):
    if not number:return original
    stem,extension=os.path.splitext(original);suffix=f' ({number})'
    return fit_name_suffix(stem,extension,suffix,limit)


def propose(item,requested):
    requested=names(requested);path=item['path']
    if not isinstance(path,str)or not os.path.isabs(path)or '\0'in path:
        raise ValueError('Choose an absolute local folder.')
    own=identity(os.lstat(path));target=identity(os.stat(path))
    if 'identity'in item and item['identity']!=own:
        raise ValueError('The selected folder changed. Refresh and choose it again.')
    if 'directory_identity' in item:
        check_directory_identity(target, item['directory_identity'])
    if not stat.S_ISDIR(target['mode']):raise ValueError('Choose a folder for these files.')
    if not os.access(path,os.W_OK|os.X_OK,effective_ids=True):
        raise ValueError('The selected folder is not writable.')
    canonical=os.path.realpath(path)
    directory=os.open(canonical,os.O_RDONLY|os.O_DIRECTORY|os.O_CLOEXEC|os.O_NOFOLLOW)
    try:
        if identity(os.fstat(directory))!=target:raise ValueError('The selected folder changed. Choose it again.')
        name_max=os.fpathconf(directory,'PC_NAME_MAX')
        limit=255 if name_max<0 else min(255,name_max)
        selected=[];used=set()
        for original in requested:
            for number in range(4096):
                candidate=unique_name(original,number,limit)
                if len(os.fsencode(candidate))>limit:raise ValueError('A file name is too long for this folder.')
                if candidate in used:continue
                try:os.stat(candidate,dir_fd=directory,follow_symlinks=False)
                except FileNotFoundError:
                    selected.append(candidate);used.add(candidate);break
            else:raise ValueError('Too many names conflict in this folder. Choose another folder.')
        if (identity(os.fstat(directory))!=target or identity(os.stat(path))!=target
                or identity(os.lstat(path))!=own or os.path.realpath(path)!=canonical):
            raise ValueError('The selected folder changed during validation. Choose it again.')
        return dict(kind='save-files',folder=path,canonical=canonical,identity=own,target=target,
            requested=requested,names=selected)
    finally:os.close(directory)


def validate(item,requested,confirmation=None):
    from pathlib import Path
    proposal=propose(item,requested)
    if confirmation is None:return dict(status='confirm',confirmation=proposal)
    if proposal!=confirmation:
        raise ValueError('The save folder or file names changed after review. Choose the folder again.')
    return dict(status='accepted',uris=[(Path(proposal['canonical'])/name).as_uri()for name in proposal['names']])
