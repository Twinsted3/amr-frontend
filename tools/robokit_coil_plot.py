"""Plot local SMAP authority and a transfer detail directly from the generated data."""
import json
import argparse
from pathlib import Path

COLORS = {'B': '#1776C5', 'G': '#088567', 'Y': '#AB7000'}


def plot(folder, output):
    import matplotlib.pyplot as plt
    from matplotlib.gridspec import GridSpec
    from matplotlib.font_manager import fontManager

    fonts = {x.name for x in fontManager.ttflist}
    plt.rcParams['font.sans-serif'] = [
        f for f in ['Microsoft YaHei', 'SimHei', 'Noto Sans CJK SC', 'DejaVu Sans'] if f in fonts
    ]
    plt.rcParams['axes.unicode_minus'] = False
    data = json.loads((folder / 'demo.smap').read_text(encoding='utf8'))
    stock = json.loads((folder / 'inventory.json').read_text(encoding='utf8'))
    pts = {p['instanceName']: p for p in data['advancedPointList']}
    xy = {n: (p['pos']['x'], p['pos']['y']) for n, p in pts.items()}
    directions = {
        (e['startPos']['instanceName'], e['endPos']['instanceName']) for e in data['advancedCurveList']
    }
    fig = plt.figure(figsize=(17.6, 11), layout='constrained')
    grid = GridSpec(3, 2, figure=fig, height_ratios=[1.9, 1.25, 1.42])
    rows = [
        (fig.add_subplot(grid[0, :]), (-93, 222, -66, 32), '全图  /  100 个固定车位    20 个暂停位    20 个充电位'),
        (fig.add_subplot(grid[1, :]), (-3, 93, 6, 30), '生产区  /  工位 24 个    双向通行    红色仅限核准穿越'),
        (fig.add_subplot(grid[2, 0]), (-2, 15, 15.5, 26.5), '红框借道  /  蓝车仅服务 BP09、BP10 及原路退出'),
        (fig.add_subplot(grid[2, 1]), (74, 92, 6.4, 18), '工位动作  /  前置调姿    低速倒入    取卸核验    正向退出'),
    ]
    for i, (ax, (left, right, bottom, top), title) in enumerate(rows):
        ax.set_xlim(left, right)
        ax.set_ylim(bottom, top)
        ax.set_aspect('equal')
        ax.set_facecolor('#F5F8FC')
        ax.set_title(title, loc='left', size=13, weight='bold', color='#16324A', pad=8)
        ax.tick_params(length=0, labelsize=8, colors='#597387')
        for edge in ax.spines.values():
            edge.set_visible(False)
        ax.grid(True, linewidth=0.55, color='#DBE5EF')
        ax.set_axisbelow(True)
        for line in data['advancedCurveList']:
            a, b = [line[k]['instanceName'] for k in ('startPos', 'endPos')]
            if a > b and (b, a) in directions:
                continue
            if i == 0 and (b, a) not in directions and (a, b) in [('GEB', 'GEC'), ('GWC', 'GWB')]:
                ax.annotate(
                    '', xy=xy[b], xytext=xy[a], arrowprops=dict(arrowstyle='->', lw=1.6, color=COLORS['G'])
                )
            red = pts[a]['role'] == pts[b]['role'] == 'shared'
            tone = '#DA4D42' if red else COLORS[pts[a]['zone']]
            ax.plot(*zip(xy[a], xy[b]), color=tone, lw=(2.6 if red else 1.35), alpha=0.92, zorder=2)

        for n, p in pts.items():
            x, y = xy[n]
            role = p['role']
            if not left < x < right or not bottom < y < top:
                continue
            tone = COLORS[p['zone']]
            if role in ('plug', 'wait', 'home', 'store'):
                ax.scatter(
                    x,
                    y,
                    s=18 if role == 'home' else 60,
                    marker={'home': 's', 'wait': 'o', 'plug': 'P', 'store': 'D'}[role],
                    edgecolors=tone,
                    facecolors='#FFFFFF' if role == 'wait' else tone,
                    lw=1,
                    zorder=4,
                )
                if role == 'store' and i == 3:
                    ax.text(
                        x,
                        y + 0.7,
                        '入库待停' if n == 'GIN' else '出库待停',
                        ha='right' if n == 'GIN' else 'left',
                        fontsize=9,
                    )
            if role == 'work':
                ax.scatter(x, y, s=[11, 26, 78, 78][i], color=tone, marker='s', zorder=5)
                if i == 1 or i >= 2:
                    shift = 1 if y > 19 else -1
                    text = (n + '  有货' if n in stock else n + '  空位') if i >= 2 else n
                    dx, dy = 0, shift * 12
                    if i == 1:
                        # Keep names in two outside rows with leaders. The short
                        # stubs face each other and have no label room in between.
                        upper = n in (
                            'BP06',
                            'BP07',
                            'BP08',
                            'BP09',
                            'BP10',
                            'YP05',
                            'YP06',
                            'YP07',
                            'YP08',
                            'GP05',
                            'GP06',
                        )
                        group_x = {
                            'BP09': 5.1,
                            'BP10': 9.0,
                            'BP06': 13.1,
                            'BP01': 6.9,
                            'BP02': 10.9,
                            'BP03': 14.9,
                            'BP04': 18.9,
                            'YP01': 23.0,
                            'GP05': 68.0,
                            'GP06': 64.0,
                            'GP04': 62.9,
                            'GP03': 67.0,
                            'GP02': 71.1,
                        }
                        label_x = group_x.get(n, x)
                        label_y = 27.5 if upper else 7.35
                        ax.plot(
                            [x, x, label_x],
                            [y, y + 0.4 if upper else y - 0.4, label_y - 0.2 if upper else label_y + 0.2],
                            color=tone,
                            alpha=0.5,
                            lw=0.7,
                            ls='--',
                            zorder=1,
                        )
                        ax.text(
                            label_x,
                            label_y,
                            n,
                            color=tone,
                            fontsize=8.4,
                            weight='bold',
                            ha='center',
                            va='center',
                            bbox=dict(facecolor='#F5F8FC', alpha=1, pad=0.5, edgecolor='none'),
                            zorder=6,
                        )
                        continue
                    if i == 2:
                        dx, dy = (-28, -16) if n == 'BP09' else (26, -16) if n == 'BP10' else (0, -17)
                    if i == 3:
                        dx, dy = (-26, 13) if n == 'GP04' else (5, 25) if n == 'GP03' else (7, 10)
                    ax.annotate(
                        text,
                        xy=(x, y),
                        xytext=(dx, dy),
                        textcoords='offset points',
                        fontsize=8.2 if i == 1 else 9,
                        ha='center',
                        color=tone,
                        weight='bold',
                        bbox=dict(facecolor='#F5F8FC', alpha=0.9, pad=0.6, edgecolor='none'),
                    )
                if i >= 2:
                    tx, ty = xy[p['workcell']['ingress'][0]]
                    ax.annotate(
                        '',
                        xy=(x + (tx - x) * 0.2, y + (ty - y) * 0.2),
                        xytext=(tx, ty),
                        arrowprops=dict(arrowstyle='->', lw=1.9, color=tone),
                    )
                    ax.scatter(tx, ty, color='white', edgecolor=tone, s=65, zorder=7)
            if role == 'turn' and i == 1:
                ax.scatter(x, y, color='white', edgecolor=tone, s=18, zorder=6)
        if i == 0:
            for x, y, c, label in [
                (-43, -61, 'B', '蓝车库 40 位'),
                (53, -55, 'Y', '黄车库 30 位'),
                (171, -39, 'G', '绿车库 30 位'),
            ]:
                ax.text(x, y, label, color=COLORS[c], fontsize=11, weight='bold', ha='center')
            ax.text(109, -9, '5 m 分向直道', color=COLORS['G'], ha='center', fontsize=9)
            ax.text(129, 27, '■  固定车位     ○  暂停与让行     ＋  充电位', color='#45556B', fontsize=10)
        if i == 2:
            ax.annotate(
                '借道 3.412 m',
                xy=(1.9336, 23),
                xytext=(4.4, 23.3),
                arrowprops=dict(arrowstyle='->', color='#DA4D42'),
                color='#B43B31',
                fontsize=10,
            )
        ax.set_xlabel('X / m', fontsize=8, color='#536C83', loc='right')
        ax.set_ylabel('Y / m', fontsize=8, color='#536C83', loc='top')
    fig.suptitle('线圈车间一楼 1.06    路线、工位与入口调姿', fontsize=20, weight='bold', color='#16324A')
    fig.supxlabel(
        '基于 DWG 彩线的仿真导航图   ·   米制坐标    +X 向右    +Y 向上   ·   空心小圆为入口转向动作点   ·   外扩车库、短入口、桩位与暂停位须现场复核',
        fontsize=10,
        color='#45556B',
    )
    if output.exists():
        raise FileExistsError(output)
    fig.savefig(output, dpi=140, bbox_inches='tight')
    plt.close(fig)


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('folder', type=Path)
    p.add_argument('output', type=Path)
    options = p.parse_args()
    plot(options.folder, options.output)
