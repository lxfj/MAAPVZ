# -*- coding: utf-8 -*-
"""mainline_push —— 主线自动推图（beta）

入口链（assets/resource/pipeline/mainline_ref/01_mainline.json）先用
MainlineConfig 把 option 参数逐个合并进模块级配置，再由 MainlinePush
执行整轮推图：

    导航（星系 -> 世界 -> 关卡 -> 模式 -> 开始战斗）
    -> 选卡（复用 SelectPlants，阵容来自 mainline_lineups.json）
    -> 战斗循环（收阳光 + 按布局计划种植 + 能量豆 + 胜负检测）
    -> 胜利点「继续」推下一关 / 失败按配置重试

阵容数据：agent/mainline_lineups.json，由攻略汇总文档逐关「推荐阵容」
提取（植物名以 select_plant/植物中英文对照表.md 为准）。攻略缺逐关
阵容的关卡用该世界 generic 通用阵容兜底并打日志；传送带/小游戏/
锁卡等 special 关卡不选卡，战斗只做收阳光 + 通用种植尝试。

世界名与关卡号按国服 720p 校准。其他世界、困难模式及战斗时序仍需实测。
坐标全部来自 agent/assets/resource/coords.json（1280x720 体系，
与无尽/地宫共用），路径从 __file__ 相对推算。
"""
import json
import re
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
MAX_WORLD_SWIPES = 18
MAX_MAP_SWIPES = 15

# 保留任务选项和阵容表的键名，只归一化星系页实际出现的别名。
_WORLD_CHARS = str.maketrans("盜灣搖滾龍機復興時來灘", "盗湾摇滚龙机复兴时来滩")
_WORLD_ALIASES = {"恐龙危机": "恐龙时代", "摩登世界": "摩登时代"}


def _world_name(text):
    name = "".join(text.split()).translate(_WORLD_CHARS)
    return _WORLD_ALIASES.get(name, name)


class _Stopped(Exception):
    """停止后立即退出当前调用栈，不触发重试。"""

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
    def check_active(self):
        tasker = self.context.tasker
        if tasker.stopping or not tasker.running:
            raise _Stopped

    def capture(self):
        self.check_active()
        image = self.ctl.post_screencap().wait().get()
        self.check_active()
        if image is None or not image.size:
            raise RuntimeError("截图失败")
        return image

    def click(self, xy, wait=0.15):
        self.check_active()
        if not self.ctl.post_click(int(xy[0]), int(xy[1])).wait().succeeded:
            raise RuntimeError(f"点击失败 {xy}")
        if wait:
            time.sleep(wait)

    def swipe(self, begin, end, duration=120):
        self.check_active()
        job = self.ctl.post_swipe(int(begin[0]), int(begin[1]),
                                  int(end[0]), int(end[1]), duration=duration)
        if not job.wait().succeeded:
            raise RuntimeError("滑动失败")

    def run_chain(self, entry, override=None):
        self.check_active()
        try:
            cloned = self.context.clone()
        except Exception:
            cloned = self.context
        detail = cloned.run_task(entry, override or {})
        self.check_active()
        return bool(detail and detail.status.succeeded)

    def recognized(self, node, image=None):
        if image is None:
            image = self.capture()
        detail = self.context.run_recognition(node, image)
        return bool(detail and detail.hit)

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

    def fill_lineup(self, world, plants):
        """选卡页需满 8 张才能开始战斗：逐关阵容优先，再按同世界
        generic 顺序去重补齐（来源仍为攻略，不随机补卡）。"""
        if len(plants) >= 8:
            return plants[:8]
        generic = (self.lineups.get(world) or {}).get("generic") or []
        filled = list(plants)
        for p in generic:
            if len(filled) >= 8:
                break
            if p not in filled:
                filled.append(p)
        if len(filled) > len(plants):
            _log(f"阵容 {len(plants)} 张不足 8，按 generic 补齐 -> {filled}")
        return filled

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
    def enter_world(self, world):
        if self.recognized("主线_点击星系"):
            if not self.run_chain("主线_点击星系"):
                _log("点击星系入口失败")
                return False
        seen = set()
        previous = None
        stalled = 0
        for step in range(MAX_WORLD_SWIPES + 1):
            # 动画中读不到标签时只在原地重读，绝不在未知页面盲滑。
            for attempt in range(3):
                if attempt:
                    time.sleep(0.5)
                detail = self.context.run_recognition("主线_寻找世界", self.capture())
                results = detail.all_results if detail else []
                _log(f"寻找 {world}，已滑动 {step}/{MAX_WORLD_SWIPES}，"
                     f"OCR={[r.text for r in results]}")
                match = next((r for r in results if _world_name(r.text) in self.lineups), None)
                if match:
                    break
            if not match:
                _log("未能确认星系界面或世界名，停止寻找")
                return False
            current = _world_name(match.text)
            if current == world:
                # 名字下方不响应点击，确认中心世界后按浮岛主体。
                if self.run_chain("主线_选择浮岛"):
                    return True
                _log(f"{world} 未出现可用的「进入」按钮，停止推图")
                return False
            if current != previous and current in seen:
                _log(f"已绕回 {current}，没有找到 {world}")
                return False
            stalled = stalled + 1 if current == previous else 0
            if stalled >= 2:
                _log(f"连续滑动后仍停留在 {current}，停止寻找 {world}")
                return False
            if step == MAX_WORLD_SWIPES:
                _log(f"滑动次数达到上限，未找到 {world}")
                return False
            seen.add(current)
            previous = current
            if not self.run_chain("主线_滑动寻找世界"):
                _log(f"第 {step + 1} 次滑动失败，最后识别到 {match.text}")
                return False

    def visible_levels(self, image):
        # 全图 OCR 容易漏掉小号数字。用星级定位，单独识别其上方的关卡号。
        detail = self.context.run_recognition("主线_寻找关卡", image)
        levels = {}
        for item in detail.all_results if detail else []:
            x, y, w, h = item.box
            cx, cy = x + w // 2, y + h // 2
            if re.fullmatch(r"[★☆]{2,3}", item.text):
                node = "主线_读取关卡号"
                digit = self.context.run_recognition(node, image, {
                    node: {"roi": [cx - 23, cy - 87, 46, 38]},
                })
                if digit and digit.hit:
                    levels[digit.best_result.text] = (cx, cy - 36)
            elif re.fullmatch(r"[1-9]|[12][0-9]|30", item.text):
                levels.setdefault(item.text, (cx, cy + 32))
        return levels

    def open_level(self, level):
        last = None
        for step in range(MAX_MAP_SWIPES + 1):
            image = self.capture()
            if not self.recognized("主线_点击星系", image):
                _log("未确认世界地图，停止选关")
                return False
            levels = self.visible_levels(image)
            _log(f"寻找第{level}关，当前可见关卡={list(levels)}")
            if str(level) in levels:
                self.click(levels[str(level)], wait=0.7)
                return True
            if not levels or step == MAX_MAP_SWIPES or last == levels:
                _log(f"无法继续定位第{level}关，停止滑动")
                return False
            last = levels
            direction = "主线_滑回起点" if level < min(map(int, levels)) else "主线_滑动寻找关卡"
            if not self.run_chain(direction):
                return False

    def navigate(self, world, mode, level, from_map=False):
        if not from_map and not self.enter_world(world):
            return False
        if not self.open_level(level):
            return False
        mode_text = "简单" if mode == "normal" else "困难"
        if world == "月球基地" and mode == "hard":
            mode_text = "专家"
        override = {
            "主线_核对关卡": {"expected": [rf"第\s*{level}\s*天"]},
            "主线_选择模式": {"expected": [mode_text]},
        }
        ok = self.run_chain("主线_核对关卡", override)
        _log(f"导航 {world} {mode} 第{level}关 from_map={from_map} -> {ok}")
        return ok

    def select_plants(self, plants):
        if not plants:
            _log("阵容为空，跳过选卡")
            return True
        # 首通剧情的对话框会在左右两侧交替出现。
        for _ in range(30):
            image = self.capture()
            if self.recognized("主线_识别选卡界面", image):
                break
            if self.recognized("主线_剧情对话", image):
                if not self.run_chain("主线_剧情对话"):
                    return False
                continue
            if self.recognized("主线_识别战斗界面", image):
                _log("已直接进入战斗，跳过选卡")
                return True
            time.sleep(0.6)
        else:
            _log("未识别到选卡或战斗界面，停止推图")
            return False
        ok = self.run_chain("主线_清空卡牌", {
            "主线_选卡": {"custom_action_param": {
                "植物列表": plants, "最多重试": 2, "占位填充": False,
            }},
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
        # 有界等待真实战场（暂停+加速双特征）；选卡页/弹窗期间绝不操作
        wait_start = time.monotonic()
        while not self.recognized("主线_识别战斗界面"):
            if self.recognized("主线_识别胜利"):
                return "win"
            if time.monotonic() - wait_start > 60:
                _log("60 秒未进入真实战场，停止操作（可能仍在选卡页）")
                return "unknown"
            time.sleep(0.8)
        _log(f"战斗开始，阵容 {plants}，种植计划 {len(plan)} 步")
        start = last_seen = time.monotonic()
        last_bean = 0.0
        idx = 0
        while time.monotonic() - start < LEVEL_TIMEOUT:
            image = self.capture()
            if self.recognized("主线_识别胜利", image):
                return "win"
            if self.recognized("主线_识别失败", image):
                return "lose"
            if self.recognized("主线_识别选卡界面", image) or \
                    not self.recognized("主线_识别战斗界面", image):
                if time.monotonic() - last_seen > 15:
                    _log("连续 15 秒未识别到战斗界面，停止操作")
                    return "unknown"
                time.sleep(0.5)
                continue
            last_seen = time.monotonic()
            self.collect_sun()
            # 每轮尝试种 3 步；卡冷却/阳光不足时点击无效，下一轮重试。
            # 计划走完后从头再走一遍（补种被吃的植物）。
            for _ in range(3):
                if not plan:
                    break
                slot, col, row = plan[idx % len(plan)]
                self.plant_at(slot, col, row)
                idx += 1
            if time.monotonic() - last_bean > BEAN_INTERVAL:
                self.use_bean(plan, plants)
                last_bean = time.monotonic()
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
            if not (set(special) & NO_SELECT_SPECIALS):
                plants = self.fill_lineup(world, plants)
            _log(f"{world} {mode} 第{level}关 阵容={plants} "
                 f"special={special} 来源={source}")
            if not self.navigate(world, mode, level, from_map=from_map):
                _log("导航失败，停止推图")
                return False
            for attempt in range(retries + 1):
                if set(special) & NO_SELECT_SPECIALS:
                    _log(f"特殊关卡 {special}，不选卡")
                elif not self.select_plants(plants):
                    return False
                result = self.battle(plants)
                _log(f"第{level}关结果: {result}（尝试 {attempt + 1}）")
                if result == "win":
                    if not self.run_chain("主线_点击继续"):
                        return False
                    time.sleep(2)
                    done += 1
                    level += 1
                    from_map = True
                    break
                if result == "unknown" or attempt == retries:
                    return False
                if result == "lose" and self.run_chain("主线_点击重新挑战"):
                    continue
                if not self.navigate(world, mode, level, from_map=True):
                    return False
        _log(f"推图完成，共通关 {done} 关，下一关 {world} 第{level}关")
        return True


@AgentServer.custom_action("MainlinePush")
class MainlinePush(CustomAction):
    def run(self, context: Context, argv: CustomAction.RunArg):
        try:
            ok = _Pusher(context).push()
        except _Stopped:
            _log("收到停止请求，已终止推图")
            ok = False
        except Exception as e:
            _log(f"推图异常: {e!r}")
            ok = False
        return CustomAction.RunResult(success=bool(ok))
