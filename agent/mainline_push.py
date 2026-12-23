# -*- coding: utf-8 -*-
"""mainline_push —— 主线自动推图（beta）

入口链（assets/resource/pipeline/mainline_ref/01_mainline.json）先用
MainlineConfig 把 option 参数逐个合并进模块级配置，再由 MainlinePush
执行整轮推图：

    导航（星系 -> 世界 -> 关卡 -> 模式 -> 开始战斗，run_task 子链）
    -> 选卡（复用 SelectPlants，阵容来自 mainline_lineups.json）
    -> 战斗循环（收阳光 + 按布局计划种植 + 能量豆 + 胜负检测）
    -> 胜利点「继续」推下一关 / 失败按配置重试

阵容数据：agent/mainline_lineups.json，由攻略汇总文档逐关「推荐阵容」
提取（植物名以 select_plant/植物中英文对照表.md 为准）。攻略缺逐关
阵容的关卡用该世界 generic 通用阵容兜底并打日志；传送带/小游戏/
锁卡等 special 关卡不选卡，战斗只做收阳光 + 通用种植尝试。

⚠️ 未实机验证：导航 OCR（世界名/关卡号/困难按钮）、失败结算文案、
种植点击时序都需按 docs/zh_cn/主线自动推图.md 的校准清单实机校准。
坐标全部来自 agent/assets/resource/coords.json（1280x720 体系，
与无尽/地宫共用），路径从 __file__ 相对推算。
"""
import json
import sys
import time
from pathlib import Path

from maa.agent.agent_server import AgentServer
from maa.custom_action import CustomAction
from maa.context import Context

_HERE = Path(__file__).resolve().parent
LINEUPS_FILE = _HERE / "mainline_lineups.json"
COORDS_FILE = _HERE / "assets" / "resource" / "coords.json"

# option 参数合并区（MainlineConfig 逐个写入，MainlinePush 读取）
CONFIG = {
    "世界": "神秘埃及",
    "起始关卡": 1,
    "模式": "normal",      # normal / hard（月球基地 hard=专家）
    "连续关数": 1,
    "失败重试": 1,
}

# 单关战斗超时（秒）：超时按失败处理，走重试/停止逻辑
LEVEL_TIMEOUT = 12 * 60
# 能量豆使用间隔（秒）
BEAN_INTERVAL = 45

# 植物角色（决定布局列位；不在表里的按输出处理）
SUN_PLANTS = {"向日葵", "原始向日葵", "双胞向日葵", "阳光菇", "阳光豆",
              "月光花", "宇宙苔藓", "黄金叶", "向日葵歌手", "能量花"}
DEFENSE_PLANTS = {"坚果", "高坚果", "全息坚果", "原始坚果墙", "宇宙坚果",
                  "爆炸坚果", "冬瓜守卫", "海带守卫"}
SUPPORT_PLANTS = {"火炬树桩", "路灯花", "咖啡豆", "莲叶", "瓷砖萝卜",
                  "重力树", "冰冻生菜", "脉冲黄桃"}
INSTANT_PLANTS = {"土豆地雷", "原始土豆地雷", "窝瓜", "樱桃炸弹", "火爆辣椒",
                  "三叶草", "寒冰菇", "毁灭菇", "能量花"}
# 不选卡的特殊关卡标记（mainline_lineups.json 的 special 字段）
NO_SELECT_SPECIALS = {"传送带", "小游戏", "无选卡", "锁卡", "系统给",
                      "单枪匹马", "我是僵尸", "疯狂博士"}

SLOT_KEYS = ["种植物_初始化_第一个槽位", "种植物_初始化_第二个槽位",
             "种植物_初始化_第三个槽位", "种植物_初始化_第四个槽位",
             "种植物_初始化_第五个槽位", "种植物_初始化_第六个槽位",
             "种植物_初始化_第七个槽位", "种植物_初始化_第八个槽位"]
SUN_ROWS = [(f"{i}阳光起始点", f"{i}阳光终点") for i in range(1, 6)]


def _log(msg):
    print(f"[mainline_push] {msg}", file=sys.stderr, flush=True)


def _parse_param(raw):
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            return json.loads(raw)
        except Exception:
            return {}
    return {}


def _load_json(path):
    # coords.json 等项目内 JSON 可能带 // 注释，宽容解析
    text = path.read_text(encoding="utf-8")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        lines = [l for l in text.splitlines()
                 if not l.strip().startswith("//")]
        return json.loads("\n".join(lines))


@AgentServer.custom_action("MainlineConfig")
class MainlineConfig(CustomAction):
    """收集一个 option 参数（每个参数节点只被一个 option 覆盖）。"""

    def run(self, context: Context, argv: CustomAction.RunArg):
        param = _parse_param(argv.custom_action_param)
        for key, value in param.items():
            if key in CONFIG:
                CONFIG[key] = value
        _log(f"参数更新: {param} -> 当前配置 {CONFIG}")
        return CustomAction.RunResult(success=True)


class _Pusher:
    def __init__(self, context: Context):
        self.context = context
        self.ctl = context.tasker.controller
        self.coords = _load_json(COORDS_FILE)
        self.lineups = _load_json(LINEUPS_FILE).get("worlds", {})

    # ---------- 基础动作 ----------
    def click(self, xy, wait=0.15):
        self.ctl.post_click(int(xy[0]), int(xy[1])).wait()
        if wait:
            time.sleep(wait)

    def swipe(self, begin, end, duration=120):
        self.ctl.post_swipe(int(begin[0]), int(begin[1]),
                            int(end[0]), int(end[1]),
                            duration=duration).wait()

    def run_chain(self, entry, override=None):
        try:
            cloned = self.context.clone()
        except Exception:
            cloned = self.context
        detail = cloned.run_task(entry, override or {})
        return detail is not None

    def recognized(self, node):
        try:
            image = self.ctl.post_screencap().wait().get()
            detail = self.context.run_recognition(node, image)
            return bool(detail and detail.hit)
        except Exception as e:
            _log(f"识别 {node} 异常: {e}")
            return False

    # ---------- 阵容与布局 ----------
    def lineup_for(self, world, mode, level):
        """返回 (植物列表, special列表, 来源说明)。"""
        w = self.lineups.get(world) or {}
        entry = (w.get("levels", {}).get(mode, {}) or {}).get(str(level))
        if entry is None and mode == "hard":
            # 攻略只有普通逐关时，困难沿用普通阵容（打日志标注）
            entry = (w.get("levels", {}).get("normal", {}) or {}).get(str(level))
            if entry and entry.get("plants"):
                return entry["plants"], entry.get("special", []), \
                    "攻略普通阵容（困难无逐关源，沿用）"
        if entry and entry.get("plants"):
            return entry["plants"], entry.get("special", []), \
                f"攻略逐关阵容（{entry.get('source', 'guide')}）"
        generic = w.get("generic") or []
        special = entry.get("special", []) if entry else []
        return generic, special, "世界通用阵容兜底（攻略缺逐关阵容）"

    def layout_plan(self, plants):
        """生成种植计划 [(槽位序号0起, 列1-9, 行1-5), ...]，按优先级排序。

        阳光植物 1-2 列、输出 3-5 列、辅助 2/5 列、防御 6 列；
        瞬发植物不占固定格，排在计划末尾轮流种到 7 列。
        同一植物多列时先种满一列再下一列。布局为通用策略，
        攻略逐关布局未结构化，需实机按关调整（见 docs 校准清单）。
        """
        plan = []
        used = set()

        def add(slot, cols):
            for col in cols:
                for row in range(1, 6):
                    if (col, row) not in used:
                        used.add((col, row))
                        plan.append((slot, col, row))

        sun = [i for i, p in enumerate(plants) if p in SUN_PLANTS]
        defense = [i for i, p in enumerate(plants) if p in DEFENSE_PLANTS]
        support = [i for i, p in enumerate(plants)
                   if p in SUPPORT_PLANTS and p not in SUN_PLANTS]
        instant = [i for i, p in enumerate(plants)
                   if p in INSTANT_PLANTS and p not in SUN_PLANTS]
        output = [i for i in range(len(plants))
                  if i not in sun + defense + support + instant]
        # 先每行一株阳光 + 一株输出，保证开局成型，再补满
        for i in sun[:1]:
            add(i, [1])
        for i in output[:1]:
            add(i, [3])
        for i in sun:
            add(i, [1, 2])
        for i in output:
            add(i, [3, 4, 5])
        for i in support:
            add(i, [2, 5])
        for i in defense:
            add(i, [6])
        for i in instant:
            for row in range(1, 6):
                plan.append((i, 7, row))
        return plan

    # ---------- 导航 ----------
    def navigate(self, world, mode, level, from_map=False):
        mode_text = "简单" if mode == "normal" else "困难"
        if world == "月球基地" and mode == "hard":
            mode_text = "专家"
        override = {
            "主线_寻找世界": {"expected": [world]},
            "主线_寻找关卡": {"expected": [str(level)]},
            "主线_选择模式": {"expected": [mode_text]},
        }
        entry = "主线_寻找关卡入口" if from_map else "主线_点击星系"
        ok = self.run_chain(entry, override)
        _log(f"导航 {world} {mode} 第{level}关 from_map={from_map} -> {ok}")
        return ok

    def select_plants(self, plants):
        if not plants:
            _log("阵容为空，跳过选卡")
            return True
        if not self.recognized("主线_识别选卡界面"):
            _log("未识别到选卡界面（可能是锁卡/传送带关），跳过选卡")
            return True
        ok = self.run_chain("主线_选卡", {
            "主线_选卡": {"custom_action_param": {"植物列表": plants}},
        })
        _log(f"选卡 {plants} -> {ok}")
        return ok

    # ---------- 战斗 ----------
    def collect_sun(self):
        for begin_key, end_key in SUN_ROWS:
            begin, end = self.coords.get(begin_key), self.coords.get(end_key)
            if begin and end:
                self.swipe(begin, end, duration=100)

    def plant_at(self, slot, col, row):
        slot_xy = self.coords.get(SLOT_KEYS[slot]) if slot < len(SLOT_KEYS) else None
        cell_xy = self.coords.get(f"种植物_初始化_格子{col}_{row}")
        if not slot_xy or not cell_xy:
            _log(f"坐标缺失 slot={slot} 格子{col}_{row}，跳过")
            return
        self.click(slot_xy, wait=0.1)
        self.click(cell_xy, wait=0.1)

    def use_bean(self, plan, plants):
        bean_xy = self.coords.get("种植物_初始化_能量豆位置")
        if not bean_xy or not self.recognized("主线_识别能量豆"):
            return
        # 喂给计划里第一株输出植物的位置
        for slot, col, row in plan:
            if plants[slot] not in SUN_PLANTS | DEFENSE_PLANTS:
                cell = self.coords.get(f"种植物_初始化_格子{col}_{row}")
                if cell:
                    self.click(bean_xy, wait=0.2)
                    self.click(cell, wait=0.2)
                    _log(f"能量豆 -> {plants[slot]} 格子{col}_{row}")
                return

    def battle(self, plants):
        """战斗循环，返回 'win' / 'lose' / 'timeout'。"""
        plan = self.layout_plan(plants)
        _log(f"战斗开始，阵容 {plants}，种植计划 {len(plan)} 步")
        start = time.time()
        last_bean = 0.0
        idx = 0
        while time.time() - start < LEVEL_TIMEOUT:
            if self.recognized("主线_识别胜利"):
                return "win"
            if self.recognized("主线_识别失败"):
                return "lose"
            self.collect_sun()
            # 每轮尝试种 3 步；卡冷却/阳光不足时点击无效，下一轮重试。
            # 计划走完后从头再走一遍（补种被吃的植物）。
            for _ in range(3):
                if not plan:
                    break
                slot, col, row = plan[idx % len(plan)]
                self.plant_at(slot, col, row)
                idx += 1
            if time.time() - last_bean > BEAN_INTERVAL:
                self.use_bean(plan, plants)
                last_bean = time.time()
            time.sleep(1.0)
        return "timeout"

    # ---------- 主循环 ----------
    def push(self):
        world = str(CONFIG["世界"])
        mode = str(CONFIG["模式"])
        level = int(CONFIG["起始关卡"])
        count = int(CONFIG["连续关数"])
        retries = int(CONFIG["失败重试"])
        _log(f"开始推图: {world} {mode} 从第{level}关起推 {count} 关，"
             f"失败重试 {retries} 次")
        done = 0
        from_map = False
        while done < count:
            plants, special, source = self.lineup_for(world, mode, level)
            if plants and not (set(plants) & SUN_PLANTS) \
                    and not (set(special) & NO_SELECT_SPECIALS):
                _log("阵容无阳光植物，补向日葵到首位（通用策略，非攻略原文）")
                plants = ["向日葵"] + [p for p in plants if p != "向日葵"]
                plants = plants[:8]
            _log(f"{world} {mode} 第{level}关 阵容={plants} "
                 f"special={special} 来源={source}")
            attempt = 0
            while True:
                if not self.navigate(world, mode, level, from_map=from_map):
                    _log("导航失败，停止推图（见 docs 校准清单）")
                    return done > 0
                if set(special) & NO_SELECT_SPECIALS:
                    _log(f"特殊关卡 {special}，不选卡")
                else:
                    self.select_plants(plants)
                result = self.battle(plants)
                _log(f"第{level}关结果: {result}（尝试 {attempt + 1}）")
                if result == "win":
                    self.run_chain("主线_点击继续")
                    time.sleep(2)
                    done += 1
                    level += 1
                    from_map = True
                    break
                attempt += 1
                if attempt > retries:
                    _log(f"第{level}关失败且重试耗尽，停止推图")
                    return done > 0
                # 失败后优先点「重新挑战」直接重开本关；
                # 点不到则回地图重新导航。
                if self.recognized("主线_识别失败"):
                    self.run_chain("主线_点击重新挑战")
                    # 重新挑战后通常回到选卡界面
                    if not (set(special) & NO_SELECT_SPECIALS):
                        self.select_plants(plants)
                    result = self.battle(plants)
                    _log(f"第{level}关重开结果: {result}")
                    if result == "win":
                        self.run_chain("主线_点击继续")
                        time.sleep(2)
                        done += 1
                        level += 1
                        from_map = True
                        break
                    attempt += 1
                    if attempt > retries:
                        _log(f"第{level}关失败且重试耗尽，停止推图")
                        return done > 0
                from_map = True
        _log(f"推图完成，共通关 {done} 关，下一关 {world} 第{level}关")
        return True


@AgentServer.custom_action("MainlinePush")
class MainlinePush(CustomAction):
    def run(self, context: Context, argv: CustomAction.RunArg):
        try:
            ok = _Pusher(context).push()
        except Exception as e:
            _log(f"推图异常: {e!r}")
            ok = False
        return CustomAction.RunResult(success=bool(ok))
