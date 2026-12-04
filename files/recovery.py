"""Inspect and explicitly roll back interrupted file tasks without overwriting."""
import hashlib
import json
import os
from pathlib import Path
import uuid

import task_worker as w


class Blocked(ValueError): pass


def same_item(current, expected):
    return current is not None and all(current['identity'][k]==value for k,value in expected.items() if k!='ctime')


def relocated_path(path, binding):
    if not binding:
        return path
    location = Path(path)
    original = Path(binding['original'])
    if location.is_relative_to(original):
        return str(Path(binding['current']) / location.relative_to(original))
    return path


def check_relocated_directory(binding):
    if not binding:
        return
    directory = binding['current']
    try:
        current = w.identity(directory)
    except OSError:
        current = None
    if current is None or any(current[key] != binding[key] for key in ('dev', 'ino')):
        raise Blocked('The relocated destination folder is missing or changed. Review its last known location: '+directory)


def trash_item_at_location(info, binding):
    item = info['item']
    return dict(item, path=relocated_path(item['path'], binding), info=relocated_path(item['info'], binding))


def inspect(request, channel, directory):
    task_id=request['target_id']
    if str(uuid.UUID(task_id))!=task_id:raise ValueError('Invalid task ID')
    path=directory/(task_id+'.json');raw=path.read_bytes();value=json.loads(raw)
    plan=dict(target_id=task_id,actions=[],locations={},parents={},journal_sha256=hashlib.sha256(raw).hexdigest(),can_apply=False,message='')
    binding = value.get('relocated_destination')
    virtual={}
    def snapshot(location):
        location=str(location)
        if location not in plan['locations']:
            channel.poll()
            if w.exists(location):
                before=w.identity(location)
                fingerprints=w.tree_fingerprints(location,channel,algorithm=value.get('content_fingerprint'))
                if w.identity(location)!=before:raise Blocked('An item changed while it was inspected. Review again.')
                item=dict(identity=before,**fingerprints)
            else:item=None
            plan['locations'][location]=item
            parent=str(Path(location).parent)
            # Parent identity is checked without recursively reading siblings.
            plan['parents'][parent]=w.identity(parent) if w.exists(parent) else None
            virtual[location]=item
        return virtual[location]
    def matches(location,step):
        item=snapshot(location)
        return same_item(item,step['identity']) and w.same_tree(item,step)
    def recovered(action_id,step):
        records=[s for s in value.get('recovery_mutations',[]) if s.get('action_id')==action_id]
        if not records:return False
        record=records[-1]
        if matches(record['destination'],record):return True
        if matches(record['source'],record) and snapshot(record['destination']) is None:return False
        raise Blocked('A previous recovery location changed. Its files have been kept; inspect the recorded locations manually.')
    try:
        if value.get('state') in ('completed','undone','recovered','cancelled','skipped'):
            raise Blocked('This task is already settled. Use Undo for a completed task.')
        if value.get('version')!=2:
            raise Blocked('This older task lacks recovery receipts. Its locations remain available for manual inspection.')
        check_relocated_directory(binding)
        start=value.get('undo_start',0)
        steps=value.get('mutations',[])
        for index in range(len(steps)-1,start-1,-1):
            step=steps[index];action_id='inverse-'+str(index)
            if recovered(action_id,step):continue
            source = relocated_path(step['source'], binding)
            target = relocated_path(step['destination'], binding)
            at_source,at_target=matches(source,step),matches(target,step)
            if at_source and not at_target:continue
            if not at_target or at_source:
                raise Blocked('An original task item changed or is missing. Recovery has not moved any files.')
            payload=value.get('stage') and step['source']==str(Path(value['stage'])/'payload')
            info=step.get('trash_info')
            if payload:
                label = 'Keep created folder in Trash: ' if value['operation'] == 'mkdir' else 'Keep published copy in Trash: '
                action=dict(id=action_id,kind='trash_copy',source=target,destination=None,
                            label=label+target)
            else:
                if snapshot(source) is not None:
                    raise Blocked('A previous location is now occupied. Recovery will not overwrite it: '+source)
                if info:
                    item=trash_item_at_location(info, binding)
                    if not item.get('info_text'):raise Blocked('Trash metadata is incomplete. Inspect its recorded locations manually.')
                    meta=Path(item['info'])
                    current=meta.read_text() if meta.exists() else None
                    plan.setdefault('metadata',{})[str(meta)]=current
                    if current is None and info['action']=='trash':
                        plan.setdefault('warnings',[]).append('Trash information is missing. Recovery uses the task record for the original location.')
                    if current is not None and current!=item['info_text']:
                        raise Blocked('Trash metadata changed. Recovery has kept the item.')
                    action=dict(id=action_id,kind='restore_trash' if info['action']=='trash' else 'retrash',
                                source=target,destination=source,item=item,label='Return item: '+target+' → '+source)
                else:action=dict(id=action_id,kind='rename',source=target,destination=source,label='Return item: '+target+' → '+source)
            action['expected']=virtual[target]
            plan['actions'].append(action)
            virtual[source]=virtual[target] if not payload else snapshot(source)
            virtual[target]=None
        stage=value.get('stage')
        if stage and not value.get('stage_removed'):
            stage = relocated_path(stage, binding)
            action_id='staging'
            if not recovered(action_id,{}):
                item=snapshot(stage)
                if item:
                    expected=value.get('stage_identity',{})
                    if any(item['identity'].get(k)!=expected.get(k) for k in ('dev','ino')):
                        raise Blocked('The staging folder changed. It has been kept.')
                    plan['actions'].append(dict(id=action_id,kind='trash_staging',source=stage,destination=None,expected=item,
                                                label='Keep staging folder in Trash: '+stage))
        plan.update(can_apply=True,message='Return this task to its previous locations. Copies and unfinished data are kept in Trash.' if plan['actions'] else 'No file moves are needed. Mark this task as recovered.')
        if plan.get('warnings'):plan['message']+=' '+ ' '.join(plan['warnings'])
    except (Blocked,OSError,ValueError) as error:
        plan.update(can_apply=False,message=str(error),actions=[])
    material=json.dumps(plan,sort_keys=True,ensure_ascii=True,separators=(',',':')).encode()
    plan['receipt']=hashlib.sha256(material).hexdigest()
    return plan


def apply(request, channel, directory):
    plan=inspect(request,channel,directory)
    if not plan['can_apply']:raise Blocked(plan['message'])
    if plan['receipt']!=request.get('receipt'):
        raise Blocked('Task or filesystem locations changed after review. Review recovery again; no files were moved.')
    path=directory/(plan['target_id']+'.json');value=json.loads(path.read_text())
    binding = value.get('relocated_destination')
    task=object.__new__(w.Task)
    task.channel,task.directory,task.path,task.value=channel,directory,path,value
    channel.poll();task.update('recovering',undo_available=False)
    try:
        for index,action in enumerate(plan['actions']):
            check_relocated_directory(binding)
            task.recovery_action=action['id']
            source=action['source'];kind=action['kind']
            current=dict(identity=w.identity(source),**task.fingerprints(source))
            if not same_item(current,action['expected']['identity']) or not w.same_tree(current,action['expected']):
                raise Blocked('A recovery item changed before its move. It has been kept.')
            if kind in ('trash_copy','trash_staging'):
                task.trash(source, 'recovery_saved_'+str(index), expected_source=current['identity'],
                           expected_contents=action['expected'])
            elif kind=='restore_trash':
                # The prepared trash receipt may predate its post-rename ctime.
                item=dict(action['item'],identity=current['identity'])
                task.restore(item, action['destination'], expected_contents=action['expected'], allow_missing_info=True)
            elif kind=='retrash':
                item=action['item'];info=Path(item['info'])
                w.secure_dir(info.parent);w.secure_dir(Path(item['path']).parent)
                created_info = False
                try:
                    fd=os.open(info,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
                    with os.fdopen(fd,'w') as output:
                        output.write(item['info_text']);output.flush();os.fsync(output.fileno())
                    w.sync_directory(info.parent)
                except FileExistsError:
                    if info.read_text()!=item['info_text']:raise Blocked('Trash metadata changed; nothing was overwritten.')
                else:
                    created_info = True
                try:
                    task.mutate(source, action['destination'], dict(action='trash', item=item),
                                expected_source=current['identity'], expected_contents=action['expected'])
                except (w.DestinationOccupied, w.SourceChanged):
                    if created_info and w.trash_info_matches(item):
                        info.unlink(missing_ok=True)
                        w.sync_directory(info.parent)
                    raise
            else:
                task.mutate(source, action['destination'], expected_source=current['identity'],
                            expected_contents=action['expected'])
        # If a restore syscall completed before its metadata unlink, complete
        # that bookkeeping only for exact metadata in our recorded receipts.
        for step in value.get('mutations',[])[value.get('undo_start',0):]:
            info=step.get('trash_info')
            if info and info['action']=='trash':
                item=trash_item_at_location(info, binding);meta=Path(item['info'])
                if not w.exists(item['path']) and meta.exists() and meta.read_text()==item['info_text']:
                    meta.unlink();w.sync_directory(meta.parent)
        if 'undo_start' in value:
            for field in ('trash','source_trash','replaced'):
                item=value.get(field)
                if item and w.exists(item['path']):item['identity']=w.identity(item['path'])
            task.update('completed',undo_available=True,message='Interrupted undo rolled back. You can undo this task again.')
        else:task.update('recovered',undo_available=False,message='Previous locations restored. Copies and unfinished data remain in Trash.')
    except BaseException as error:
        task.update('needs_attention',undo_available=False,message='Recovery stopped: '+str(error))
        raise
