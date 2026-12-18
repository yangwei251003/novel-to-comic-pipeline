"""Compare two 03_scripts directories by page ID. Never render or write pages."""
import argparse
import json
from pathlib import Path


def pages(folder):
    if not folder.is_dir():
        raise ValueError('Not a script directory')
    result = {}
    for file in sorted(folder.glob('*.json')):
        data = json.loads(file.read_text(encoding='utf-8-sig'))
        key = data['page_id']
        if not key or key in result:
            raise ValueError('Missing or duplicate page ID')
        result[key] = data
    return result


def compare(before, after):
    changes = {}
    for key in sorted(set(before) | set(after)):
        if key not in before or key not in after:
            changes[key] = ['新增' if key in after else '移除']
            continue
        a, b = before[key], after[key]
        if a == b:
            continue
        labels = []
        if {k:v for k,v in a.items() if k != 'panels'} != {k:v for k,v in b.items() if k != 'panels'}:
            labels.append('构图或页面设置')
        left, right = a['panels'], b['panels']
        if len(left) != len(right):
            labels.append('构图 · 分镜数量变化，检查整页')
        for n, (x, y) in enumerate(zip(left, right), 1):
            for field, label in [('characters', '角色'), ('bubbles', '气泡')]:
                if x.get(field, []) != y.get(field, []):
                    labels.append(f'第{n}格 · {label}')
            def composition(panel):
                return {k:v for k,v in panel.items() if k not in ('characters', 'bubbles')}
            if composition(x) != composition(y):
                labels.append(f'第{n}格 · 构图与动作')
        changes[key] = labels or ['字段结构变化']
    return changes


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('before', type=Path)
    parser.add_argument('after', type=Path)
    args = parser.parse_args()
    print(json.dumps(compare(pages(args.before), pages(args.after)), ensure_ascii=False, indent=2))
