"""Confirmed observations and conservative, evidence-linked progress reviews.
No moisture sensor: elapsed hanging time never implies a drying percentage.
"""
import copy
import math
import uuid
from datetime import datetime, timedelta

from .planner import quality, plan_laundry, clock_minutes
from .state import transition, preferences
from .weather import WeatherError, demo_weather

LABELS = {'washing': '已经开始洗', 'hanging': '已经晾出', 'damp': '摸起来还有点潮',
          'wet': '仍然很湿', 'dry': '已经检查干透', 'rain': '阳台正在下雨',
          'shade': '阳台没有阳光', 'sun': '阳台现在有阳光', 'availability': '临时安排有变化'}


def local_time(value, now):
    if not isinstance(value, str):
        raise ValueError('时间格式不正确')
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError('请填写完整日期和时间')
    return dt.replace(tzinfo=now.tzinfo) if dt.tzinfo is None else dt.astimezone(now.tzinfo)


def validate_feedback(task, raw, now):
    kind = raw.get('feedback')
    if kind not in LABELS:
        raise ValueError('请选择支持的现场反馈')
    phase = task['status']
    if phase in ('completed', 'cancelled'):
        raise ValueError('任务已结束，请新建任务')
    if kind in ('washing', 'hanging'):
        candidate = copy.deepcopy(task)
        transition(candidate, kind, now)
    elif phase not in ('washing', 'hanging'):
        raise ValueError('请先确认实际开始洗涤或晾出，再反馈执行情况')
    if kind in ('damp', 'wet', 'dry') and phase != 'hanging':
        raise ValueError('请先记录已晾出，再反馈衣物干湿程度')
    at = local_time(raw['occurred_at'], now) if raw.get('occurred_at') else now
    if at > now or now - at > timedelta(days=7):
        raise ValueError('实际发生时间应在现在之前，且不超过七天')
    latest = task.get('last_feedback_at') or task.get(phase + '_at')
    if latest and at < local_time(latest, now):
        raise ValueError('本次反馈早于已记录的进度，请核对时间')
    handle = raw.get('can_handle') or 'unknown'
    if handle not in ('yes', 'no', 'unknown'):
        raise ValueError('现在能否处理必须为 yes/no/unknown')
    until = local_time(raw['available_until'], now) if raw.get('available_until') else None
    if until and (until <= now or until > now + timedelta(days=7)):
        raise ValueError('本次最晚处理时间应在未来七天内')
    if kind == 'availability' and handle == 'unknown' and until is None:
        raise ValueError('请补充现在能否处理，或本次最晚能处理的时间')
    return {'feedback': kind, 'occurred_at': at.isoformat(), 'can_handle': handle,
            'available_until': until.isoformat() if until else None}


def record_feedback(session, raw, now):
    task = session['task']
    fact = validate_feedback(task, raw, now)
    kind, at = fact['feedback'], local_time(fact['occurred_at'], now)
    if kind in ('washing', 'hanging'):
        task.setdefault('execution_request', copy.deepcopy((task.get('accepted_plan') or {}).get('request', session['request'])))
        transition(task, kind, at)
    else:
        task['revision'] += 1
        task['events'].append({'at': at.isoformat(), 'source': '用户现场反馈', 'label': LABELS[kind]})
        task['events'] = task['events'][-40:]
    task['last_feedback_at'] = at.isoformat()
    task.setdefault('feedback', []).append(fact)
    task['feedback'] = task['feedback'][-40:]
    if kind in ('damp', 'wet', 'dry'):
        task['moisture'] = fact
    if kind in ('rain', 'shade', 'sun'):
        task['environment'] = fact
    if kind == 'rain':
        task['wet_risk_at'] = at.isoformat()
    if fact['can_handle'] != 'unknown':
        task['handling'] = {'value': fact['can_handle'], 'at': at.isoformat()}
    if fact['available_until']:
        task['available_until'] = fact['available_until']
    session['candidates'], session['last_plan'], session['pending_changes'] = [], None, []
    return fact


def reassess(app, session, force=False):
    task = session['task']
    home = copy.deepcopy(app.home_for(session))
    now = app.now_for(home)
    if task['status'] not in ('washing', 'hanging'):
        raise ValueError('执行后的评估需要先记录已经开始洗涤或晾出')
    request = copy.deepcopy(task.get('execution_request') or (task.get('accepted_plan') or {}).get('request') or session['request'])
    home['preferences'] = preferences(home, app.store.profile())
    base = now.replace(hour=0, minute=0, second=0, microsecond=0)
    end = base + timedelta(minutes=min(clock_minutes(request['available_end']), clock_minutes(home['preferences']['sleep_start'])))
    if task.get('available_until'):
        # Explicit temporary availability replaces the original availability, but not sleep/deadline.
        end = min(local_time(task['available_until'], now), base + timedelta(minutes=clock_minutes(home['preferences']['sleep_start'])))
    if task.get('deadline'):
        end = min(end, local_time(task['deadline'], now))
    facts, warnings = [], ['衣物含水量没有实测；不会把已晾时长换算成干燥百分比，也不保证干透。',
                           '这是本次主动评估；复查时间不会触发后台通知。']
    facts.append('本次剩余安排受限于：' + end.isoformat() + '（可处理时间、睡眠及任务期限取最早者）')
    phase = task['status']
    began = task.get(phase + '_at')
    elapsed = max(0, int((now - local_time(began, now)).total_seconds() / 60)) if began else None
    facts.append('当前进度：' + ('洗涤中' if phase == 'washing' else '晾晒中') + (f'，已记录 {elapsed} 分钟' if elapsed is not None else '，实际开始时间未知'))
    environment, moisture = task.get('environment'), task.get('moisture')
    for observation in (environment, moisture):
        if observation:
            facts.append(f"{observation['occurred_at']} 用户反馈：{LABELS[observation['feedback']]}")
    fresh_env = environment if environment and now - local_time(environment['occurred_at'], now) <= timedelta(minutes=60) else None
    if environment and not fresh_env:
        warnings.append('上次阳台观察已超过 60 分钟，需要重新查看；不当作当前环境。')
    handling = task.get('handling', {})
    can_handle = handling.get('value', 'unknown') if handling and now - local_time(handling['at'], now) <= timedelta(minutes=60) else 'unknown'
    try:
        if home.get('latitude') is None or home.get('longitude') is None:
            raise WeatherError('住宅位置尚未确认')
        weather = app.weather.get(home, force=force) if request['weather_mode'] == 'live' else demo_weather(now.date().isoformat(), request['weather_mode'], home['timezone'])
        weather_meta = {k: v for k, v in weather.items() if k not in ('rows', 'key')}
        if request['weather_mode'] != 'live':
            warnings.append('天气为合成演示情景，按实际反馈时间演算，不代表今天真实天气。')
    except WeatherError as exc:
        weather = None
        weather_meta = {'mode': request['weather_mode'], 'label': '天气暂不可用', 'error': str(exc)}
        warnings.append('天气获取失败；保留现场反馈，只给出不依赖预报的建议。')
    rows = {local_time(r['time'], now).replace(minute=0, second=0, microsecond=0): r for r in weather['rows']} if weather else {}
    risk = None
    at = now
    while at < min(end, now + timedelta(hours=8)):
        row = rows.get(at.replace(minute=0, second=0, microsecond=0))
        rate, reason = quality(row, at, home)
        if rate == 0:
            risk = {'at': at.isoformat(), 'reason': reason}
            break
        at += timedelta(minutes=15)
    if risk:
        facts.append(f"{local_time(risk['at'], now):%H:%M} 起规则判断：{risk['reason']}")
    dryer = app.store.profile().get('has_dryer', {}).get('value')  # An experimental default is not equipment confirmation.
    backup = ('如洗护标签允许，可转入烘干机；烘干时长需要看设备程序。' if dryer == 'yes' else
              '先移到室内通风处继续干燥；你已确认没有烘干机。' if dryer == 'no' else
              '先移到室内通风处；若有烘干机且洗护标签允许，再考虑烘干。')
    action, reason, checkpoint, schedule = '', '', None, None
    urgency = 'normal'
    rain = fresh_env and fresh_env['feedback'] == 'rain'
    imminent = risk and local_time(risk['at'], now) <= now + timedelta(minutes=60) and risk['reason'] in ('降雨风险', '风速偏大')
    if phase == 'hanging' and (rain or imminent):
        urgency = 'attention'
        action = '现在先把衣物移到避雨、安全的位置。' if can_handle != 'no' else '你现在无法处理；回家后先检查衣物是否淋湿、污染或有异味。'
        reason = '你报告现场下雨，优先采用现场情况。' if rain else '接下来一小时内预报存在降雨或大风风险，原晾晒安排需要调整。'
        if can_handle == 'no':
            action += ' 若确实淋雨受污染或有异味，先重洗，再继续干燥。'
        action += ' ' + backup
    elif phase == 'hanging' and moisture and moisture['feedback'] == 'dry' and (not task.get('wet_risk_at') or local_time(moisture['occurred_at'], now) > local_time(task['wet_risk_at'], now)):
        action = '你已检查干透，可以收回；收回后确认完成。' if can_handle != 'no' else '你之前已检查干透，但现在无法处理；方便时重新确认没有返潮，再收回。'
        reason = '依据你的触摸检查，不再沿用原计划的预计干燥时间。'
    elif phase == 'washing':
        remaining = max(0, request['wash_minutes'] - elapsed) if elapsed is not None else None
        facts.append('洗涤剩余时长仅由原设定与实际开始时间推算，未连接洗衣机。')
        if remaining is None or remaining == 0:
            action = '先确认洗衣机是否已经结束；结束并晾出后，记录“已经晾出”。'
            reason = '设定时长已经走完或缺少实际开始时间，不能据此自动认为洗涤完成。'
        elif end <= now + timedelta(minutes=remaining + 15) or rain or (fresh_env and fresh_env['feedback'] == 'shade'):
            action = '洗完后需要调整干燥方式。' + backup
            reason = '扣除剩余洗涤和晾挂时间，已没有足够可用时间，或现场不适合直接晾出。'
            urgency = 'attention'
        elif weather:
            start = now.replace(second=0, microsecond=0) + timedelta(minutes=1 if now.second or now.microsecond else 0)
            args = dict(request, date=now.date().isoformat(), available_start=start.strftime('%H:%M'), available_end=end.strftime('%H:%M'),
                        wash_minutes=max(15, min(240, math.ceil(remaining))), observation='unknown')
            plan = plan_laundry(args, home, weather, now)
            schedule = plan['best']
            fixed_start = start + timedelta(minutes=(-start.minute) % 15)
            if schedule and schedule['start'] != fixed_start.strftime('%H:%M'):
                schedule = None  # A running washing machine cannot postpone its own start.
            if schedule:
                action = f"按剩余洗涤时间重算，约 {schedule['hang']} 晾出，约 {schedule['finish']} 起检查是否干透。"
                reason = '已用实际开始时间重算；剩余洗涤不足 15 分钟时保守按 15 分钟计算。时间仍为规则估计。'
            else:
                action = '洗完后不要继续依赖原来的自然晾晒计划。' + backup
                reason = plan['summary'] if not plan['best'] else '实际洗涤已经开始，从预计洗完时间出发未找到连续可行的晾晒窗口；不会假设洗衣机可以推迟启动。'
                urgency = 'attention'
        else:
            action, reason = '先完成当前洗涤，晾出前查看阳台并重新评估。', '天气信息不足，不能更新可行时段。'
    elif end <= now or can_handle == 'no':
        action = ('本次可处理时间已经用完。' if end <= now else '你现在无法处理衣物。') + ' 可处理时先检查干湿，再决定是否收回或换干燥方式。' + backup
        reason = '不能继续按原计划承诺完成；目前也无法替你移动衣物。'
        urgency = 'attention'
    elif not weather or (risk and local_time(risk['at'], now) <= now):
        action = '先查看衣物和阳台情况；仍湿时考虑调整干燥方式。' + backup
        reason = '当前没有足够的天气依据或可靠的连续晾晒窗口。'
        urgency = 'attention'
    else:
        limit = min(end, local_time(risk['at'], now) if risk else end, now + timedelta(minutes=30))
        checkpoint = limit.isoformat()
        action = f"建议 {limit:%H:%M} 再摸一下厚处和接缝，仍潮就重新反馈。"
        reason = '后续暂有可用窗口，但衣物的实际含水量未知；这是复查时间，不是保证干透的时间。'
        if fresh_env and fresh_env['feedback'] == 'shade':
            reason += ' 你报告无阳光，原日照估计不能直接沿用。'
        if moisture and moisture['feedback'] in ('damp', 'wet'):
            reason += ' 已采用你报告仍潮/湿的事实，不再认为原定时间到了就已干。'
    if now.hour * 60 + now.minute < clock_minutes(home['preferences']['sleep_end']) or now.hour * 60 + now.minute >= clock_minutes(home['preferences']['sleep_start']):
        warnings.append('当前处于睡眠时段；这里只回应你的主动查看，不安排或发送打扰通知。')
    old = (task.get('accepted_plan') or {}).get('best')
    review = {'id': 'R-' + uuid.uuid4().hex[:8], 'title': '根据实际进度，调整下一步', 'summary': action,
              'reason': reason, 'urgency': urgency, 'checkpoint': checkpoint, 'schedule': schedule,
              'previous_schedule': old, 'facts': facts, 'warnings': warnings, 'weather': weather_meta,
              'evaluated_at': now.isoformat(), 'task_revision': task['revision'], 'profile_snapshot': app.store.profile(),
              'request': request, 'can_handle': can_handle}
    session['last_review'] = review
    task['schedule_note'] = '原计划已转为历史对照，请以最新进度评估和实际检查为准。'
    return review
