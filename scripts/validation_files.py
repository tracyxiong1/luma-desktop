"""Drive a file action through the visible Files toolbar or its Actions menu."""

from validation import wait


def invoke_file_action(name, view, click, press):
    ui = view()
    direct = ui.get(name, {})
    if not ui.get('compactWidth') and direct.get('width', 0) > 0:
        def ready():
            box = view().get(name, {})
            return box if box.get('enabled') else None

        click(wait(ready, f'enabled Files button {name}'))
        return

    click(ui.get('fileActionsButton') or ui['compactActionsButton'])
    ui = wait(lambda: (menu := view()).get('compactActionsOpen') and menu, 'the Files Actions menu opens')
    visited = set()
    while True:
        item = next(row for row in ui['compactActions'] if row['name'] == name)
        assert item['geometry']['enabled'], f'Files action {name} is disabled'
        index = ui['compactActionsIndex']
        if item['index'] == index:
            wait(lambda: any(row['name'] == name and row['inView'] and row['geometry']['focused']
                             for row in view()['compactActions']), f'the focused {name} is inside the menu')
            press('Return')
            return
        assert index not in visited, f'keyboard focus could not reach Files action {name}'
        visited.add(index)
        press('Down')
        ui = wait(lambda: (menu := view())['compactActionsIndex'] != index and menu,
                  'the Actions menu advances keyboard focus')
