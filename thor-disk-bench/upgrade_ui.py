from pathlib import Path
p=Path('thor-disk-bench/app.py');s=p.read_text(encoding='utf-8')
pos=s.index('\ndef main():')
s=s[:pos]+'''
def error_feedback(error):
    raw = str(error); low = raw.lower()
    rules = [
        (('input/output error', 'i/o error', 'errno 5', '设备断开'), 'E_IO', '磁盘读写或连接异常', '停止测试，检查 USB 线、硬盘盒和供电；恢复连接后刷新磁盘。不要直接重复写入。'),
        (('devicebusy', 'target is busy', 'device is busy'), 'E_BUSY', '分区正在被其他程序使用', '关闭此分区内的文件和文件管理器，并让终端退出该目录，再卸载。'),
        (('permission denied', '权限', 'not authorized', 'authentication'), 'E_PERMISSION', '权限不足或授权未完成', '使用桌面登录用户操作，检查挂载目录写权限；格式化需完成管理员认证。'),
        (('no space', '空间不足'), 'E_SPACE', '可用空间不足', '减小测试文件大小或释放空间，保留至少 256 MiB 或测试大小的 5%。'),
        (('read-only', '只读'), 'E_READONLY', '磁盘只读或受保护', '选择可写的数据分区；检查文件系统状态，不要对系统盘测试。'),
        (('verify failed', 'bad magic', 'crc', 'checksum'), 'E_VERIFY', '完整性校验失败', '保留报告，检查连接与磁盘健康；本轮数据不能判为通过。'),
        (('invalid argument', 'direct'), 'E_DIRECT', '文件系统或设备不支持当前直接 I/O', '检查文件系统和挂载方式；建议使用原生 ext4 数据分区后重新测试。'),
        (('系统盘',), 'E_PROTECTED', '系统盘受保护', '请选择独立的数据盘，系统盘上的其他分区也禁止操作。'),
        (('大小', '轮数', 'could not convert', 'invalid literal'), 'E_INPUT', '测试参数无效', '大小填写正数且为整 MiB；轮数为 1–10000 的整数。'),
        (('未挂载', '先挂载', '先选择', '已变化'), 'E_DEVICE', '设备选择或挂载状态无效', '刷新并选择目标分区，挂载后再开始测试。'),
        (('no such file', 'not found'), 'E_MISSING', '设备、文件或依赖不存在', '刷新设备；确认 fio、udisks2 和文件系统工具已正确安装。'),
        (('timed out', 'timeout'), 'E_TIMEOUT', '操作超时', '检查设备连接和系统状态；确认操作结束后再重试。'),
    ]
    for needles, code, title, advice in rules:
        if any(n in low for n in needles): return {'code':code, 'title':title, 'advice':advice, 'detail':raw}
    return {'code':'E_OPERATION', 'title':'操作未完成', 'advice':'查看下方原始错误和日志，修正原因后再重试；可导出日志供排查。', 'detail':raw}

''' +s[pos:]
a=s.index("    root = tk.Tk();");b=s.index('    progress = tk.DoubleVar',a)
s=s[:a]+'''    root = tk.Tk(); root.title('Thor 磁盘测试 · 1.1.0'); root.geometry('1240x880'); root.minsize(1000, 760)
    root.configure(background='#eef2f7')
    style = ttk.Style(root); style.theme_use('clam')
    style.configure('.', font=('Sans', 10), background='#eef2f7', foreground='#18283f')
    style.configure('TButton', padding=(12, 7))
    style.configure('Primary.TButton', background='#2563eb', foreground='white')
    style.map('Primary.TButton', background=[('active','#1d4ed8'),('disabled','#94a3b8')])
    style.configure('Treeview', rowheight=28, background='white', fieldbackground='white')
    style.configure('Treeview.Heading', font=('Sans',10,'bold'), padding=6)
    style.configure('TLabelframe.Label', font=('Sans',11,'bold'))
    events = queue.Queue(); cancel = threading.Event()
    state = {'rows': {}, 'busy': False, 'proc': None, 'report': None, 'testing':False, 'outcome':'就绪', 'started':None}
    reports = Path.home() / '.local/share/thor-disk-bench/reports'; reports.mkdir(parents=True, exist_ok=True)
    top = ttk.Frame(root, padding=(18,12)); top.pack(fill='x')
    ttk.Label(top, text='THOR  /  磁盘测试', font=('Sans',21,'bold')).pack(side='left')
    status = tk.StringVar(value='就绪'); ttk.Label(top,textvariable=status,font=('Sans',12,'bold')).pack(side='right')
    diskbox = ttk.LabelFrame(root, text='01  选择磁盘', padding=10); diskbox.pack(fill='x',padx=18,pady=(0,10))
    disktools = ttk.Frame(diskbox); disktools.pack(fill='x',pady=(0,6))
    columns = ('device', 'size', 'fs', 'mount', 'model', 'serial', 'transport', 'protection')
    diskgrid=ttk.Frame(diskbox);diskgrid.pack(fill='x');diskgrid.columnconfigure(0,weight=1)
    table = ttk.Treeview(diskgrid, columns=columns, show='headings', height=5,selectmode='browse')
    for col,title,width in zip(columns,('设备 / 分区','容量 GiB','格式','挂载点','型号','序列号','接口','状态'),(150,90,75,210,170,130,65,110)):
        table.heading(col,text=title);table.column(col,width=width,minwidth=60)
    table.grid(row=0,column=0,sticky='nsew')
    dy=ttk.Scrollbar(diskgrid,orient='vertical',command=table.yview);dy.grid(row=0,column=1,sticky='ns')
    dx=ttk.Scrollbar(diskgrid,orient='horizontal',command=table.xview);dx.grid(row=1,column=0,sticky='ew')
    table.configure(yscrollcommand=dy.set,xscrollcommand=dx.set)
    table.tag_configure('protected',foreground='#64748b');table.tag_configure('data',foreground='#166534')
    info = tk.StringVar(value='选择已挂载的数据分区；系统盘自动保护。')
    ttk.Label(diskbox,textvariable=info,wraplength=1120).pack(fill='x',pady=(8,0))
    controls = ttk.LabelFrame(root, text='02  测试配置', padding=10); controls.pack(fill='x',padx=18,pady=(0,10))
    sizevar = tk.StringVar(value='10'); unit = tk.StringVar(value='GiB'); rounds = tk.StringVar(value='1')
    configrow=ttk.Frame(controls);configrow.pack(fill='x')
    ttk.Label(configrow,text='文件大小').pack(side='left')
    sizeentry=ttk.Entry(configrow,textvariable=sizevar,width=8);sizeentry.pack(side='left',padx=6)
    unitentry=ttk.Combobox(configrow,textvariable=unit,values=['GiB','MiB'],state='readonly',width=5);unitentry.pack(side='left')
    ttk.Label(configrow,text='   测试轮数').pack(side='left')
    roundentry=ttk.Entry(configrow,textvariable=rounds,width=6);roundentry.pack(side='left',padx=6)
    ttk.Label(configrow,text='  1 MiB 块 · QD1 · 直接 I/O · CRC32C').pack(side='left',padx=10)
    actionrow=ttk.Frame(controls);actionrow.pack(fill='x',pady=(8,0))
    progressbox=ttk.LabelFrame(root,text='03  测试进度与结果',padding=10);progressbox.pack(fill='x',padx=18,pady=(0,10))
    phasevar=tk.StringVar(value='等待开始');elapsedvar=tk.StringVar(value='已用时 00:00')
    phasehead=ttk.Frame(progressbox);phasehead.pack(fill='x',pady=(0,6))
    ttk.Label(phasehead,textvariable=phasevar).pack(side='left');ttk.Label(phasehead,textvariable=elapsedvar).pack(side='right')
''' +s[b:]
s=s.replace("tk.Canvas(root, height=28", "tk.Canvas(progressbox, height=28").replace("bar.pack(fill='x', padx=12)","bar.pack(fill='x')")
a=s.index("    log = tk.Text(root");b=s.index('    def selected():',a)
s=s[:a]+'''    cards=ttk.Frame(progressbox);cards.pack(fill='x',pady=(10,0))
    metrics={}
    for key,title in [('write','顺序写入'),('read','顺序读取'),('verify','完整性校验')]:
        card=ttk.Frame(cards,padding=(12,4));card.pack(side='left',fill='x',expand=True)
        ttk.Label(card,text=title).pack(anchor='w');metrics[key]=tk.StringVar(value='—')
        ttk.Label(card,textvariable=metrics[key],font=('Sans',18,'bold')).pack(anchor='w')
    notebook=ttk.Notebook(root);notebook.pack(fill='both',expand=True,padx=18,pady=(0,12))
    detailtab=ttk.Frame(notebook,padding=8);logtab=ttk.Frame(notebook,padding=8);errtab=ttk.Frame(notebook,padding=8)
    notebook.add(detailtab,text='每轮结果');notebook.add(logtab,text='运行日志');notebook.add(errtab,text='错误与处理建议')
    resulttable=ttk.Treeview(detailtab,columns=('round','stage','speed','time','bytes','iops'),show='headings',height=4)
    for col,title in zip(('round','stage','speed','time','bytes','iops'),('轮次','阶段','速度 MiB/s','耗时 s','完成 MiB','IOPS')):
        resulttable.heading(col,text=title);resulttable.column(col,width=140,anchor='center')
    resulttable.pack(fill='both',expand=True)
    log=tk.Text(logtab,height=6,wrap='word',state='disabled',font=('Monospace',10),background='#101b2e',foreground='#d6e3f5',padx=10,pady=8)
    scroll=ttk.Scrollbar(logtab,command=log.yview);scroll.pack(side='right',fill='y');log.configure(yscrollcommand=scroll.set);log.pack(fill='both',expand=True)
    errorview=tk.Text(errtab,height=6,wrap='word',state='disabled',background='#fff7ed',foreground='#9a3412',padx=10,pady=8)
    errorview.pack(fill='both',expand=True)
    footer=ttk.Frame(root,padding=(18,0,18,10));footer.pack(fill='x')
    reportvar=tk.StringVar(value='报告自动保存在用户目录；支持 JSON 导出。')
    ttk.Label(footer,textvariable=reportvar,wraplength=800).pack(side='left')
    def write(msg):
        log.configure(state='normal');log.insert('end',time.strftime('[%H:%M:%S] ')+msg+'\\n');log.see('end');log.configure(state='disabled')
    def show_error(error):
        feedback=error_feedback(error)
        text=f"{feedback['code']}  {feedback['title']}\\n\\n处理建议：{feedback['advice']}\\n\\n原始错误：\\n{feedback['detail']}"
        errorview.configure(state='normal');errorview.delete('1.0','end');errorview.insert('end',text);errorview.configure(state='disabled')
        write(text);notebook.select(errtab);state['outcome']='操作失败';status.set('操作失败 · '+feedback['code']);bar.itemconfigure(fill,fill='#dc2626')
    root.report_callback_exception=lambda kind,value,tb:show_error(value)
''' +s[b:]
s=s.replace("n.get('tran') or '—', '系统盘保护' if n['protected'] else ('只读' if n['ro'] else '可选择')))","n.get('tran') or '—', '系统盘保护' if n['protected'] else ('只读' if n['ro'] else '可选择')), tags=('protected' if n['protected'] else 'data',))")
s=s.replace("except Exception as e: messagebox.showerror('操作失败', str(e))", "except Exception as e: show_error(e)")
s=s.replace('    def task(fn):','    def task(fn, testing=False):').replace("state['busy'] = True; cancel.clear(); progress.set(0); draw_progress(); status.set('执行中')", "state.update(busy=True,testing=testing,outcome='操作完成',started=time.monotonic()); cancel.clear(); progress.set(0); draw_progress(); status.set('执行中')\n        bar.itemconfigure(fill,fill='#2563eb');toggle_controls(True)")
s=s.replace("        mount = Path(mounts[0]); size = int(float(sizevar.get()) * (2**30 if unit.get() == 'GiB' else 2**20)); count = int(rounds.get())", "        mount = Path(mounts[0])\n        try: size = int(float(sizevar.get()) * (2**30 if unit.get() == 'GiB' else 2**20)); count = int(rounds.get())\n        except (ValueError, OverflowError): raise RuntimeError('大小或轮数格式无效')\n        missing=[name for name in ('fio','lsblk') if not shutil.which(name)]\n        if missing: raise RuntimeError('not found: '+', '.join(missing))\n        if not os.access(mount,os.W_OK): raise RuntimeError('permission denied: '+str(mount))\n        resulttable.delete(*resulttable.get_children());state['report']=None;reportvar.set('测试进行中，报告尚未生成')\n        for value in metrics.values(): value.set('—')")
s=s.replace("events.put(('log', f'第 {i+1}/{count} 轮：{label}，{size/2**30:.3f} GiB'))", "events.put(('phase', f'第 {i+1}/{count} 轮 · {label}'))\n                        events.put(('log', f'第 {i+1}/{count} 轮：{label}，{size/2**30:.3f} GiB'))")
s=s.replace("if entry[mode]['bytes'] != size: raise RuntimeError('完成字节数与请求大小不符')", "if entry[mode]['bytes'] != size: raise RuntimeError('完成字节数与请求大小不符')\n                        events.put(('metric',(i+1,mode,label,entry[mode])))")
s=s.replace("events.put(('log', '未通过：' + str(e)))", "report['feedback']=error_feedback(e)\n                events.put(('log', '未通过：' + str(e)))\n                if report['status']=='FAIL': events.put(('error',str(e)))")
s=s.replace("except OSError as e: report['cleanup'] = str(e); events.put(('log', '测试文件清理失败：' + str(directory)))", "except OSError as e:\n                        report['cleanup'] = str(e);report['residual_path']=str(directory)\n                        if report['status']=='PASS': report['status']='WARNING'\n                        events.put(('error','测试文件清理失败：'+str(directory)+'\\n'+str(e)))")
s=s.replace("events.put(('report', str(dest)));", "events.put(('outcome',report['status']));events.put(('report', str(dest)));",1)
s=s.replace('        task(work)\n    def mount_action', '        task(work, testing=True)\n    def mount_action')
a=s.index("    for label, fn in [('刷新'");b=s.index('    def selection(event):',a)
s=s[:a]+'''    buttons=[]
    for label,fn in [('刷新磁盘',refresh),('挂载',lambda:mount_action()),('卸载',lambda:mount_action(True)),('格式化…',format_action)]:
        button=ttk.Button(disktools,text=label,command=guard(fn));button.pack(side='left',padx=(0,6));buttons.append(button)
    def preset():sizevar.set('64');unit.set('MiB');rounds.set('1')
    button=ttk.Button(actionrow,text='快速验证 · 64 MiB',command=guard(preset));button.pack(side='left');buttons.append(button)
    button=ttk.Button(actionrow,text='开始测试',style='Primary.TButton',command=guard(start));button.pack(side='right',padx=4);buttons.append(button)
    def stop():
        if state['testing'] and state['busy']:
            cancel.set();status.set('正在停止，等待 I/O 结束和文件清理');stopbutton.configure(state='disabled')
    stopbutton=ttk.Button(actionrow,text='停止测试',command=stop,state='disabled');stopbutton.pack(side='right',padx=4)
    def toggle_controls(busy):
        for button in buttons:button.configure(state='disabled' if busy else 'normal')
        for widget in (sizeentry,roundentry):widget.configure(state='disabled' if busy else 'normal')
        unitentry.configure(state='disabled' if busy else 'readonly')
        stopbutton.configure(state='normal' if busy and state['testing'] else 'disabled')
    def save_log():
        dest=filedialog.asksaveasfilename(defaultextension='.txt',initialfile='thor-disk-log.txt')
        if dest:Path(dest).write_text(log.get('1.0','end'),encoding='utf-8');status.set('日志已导出')
    def history():
        path=filedialog.askopenfilename(initialdir=reports,filetypes=[('测试报告','*.json')])
        if not path:return
        report=json.loads(Path(path).read_text(encoding='utf-8'))
        if not isinstance(report.get('rounds'),list) or 'status' not in report:raise RuntimeError('无效的测试报告')
        resulttable.delete(*resulttable.get_children())
        for value in metrics.values():value.set('—')
        for row in report['rounds']:
            for mode,label in [('write','顺序写入'),('read','顺序读取'),('verify','完整性校验')]:
                if mode in row:render_metric((row['round'],mode,label,row[mode]))
        state['report']=path;reportvar.set(path);status.set('历史报告 · '+report['status']);notebook.select(detailtab)
        if report.get('error'):show_error(report['error'])
    for label,fn in [('导出报告',export),('历史报告',history),('导出日志',save_log)]:
        button=ttk.Button(footer,text=label,command=guard(fn));button.pack(side='right',padx=3);buttons.append(button)
    def render_metric(value):
        number,mode,label,data=value
        metrics[mode].set('通过' if mode=='verify' else f"{data['MiB/s']:.2f} MiB/s")
        resulttable.insert('','end',values=(number,label,f"{data['MiB/s']:.2f}",f"{data['seconds']:.2f}",f"{data['bytes']/2**20:.1f}",f"{data['IOPS']:.1f}"))
        notebook.select(detailtab)
''' +s[b:]
s=s.replace("elif kind == 'error': write('错误：' + value); messagebox.showerror('执行失败', value)","elif kind == 'error': show_error(value)\n                elif kind == 'phase': phasevar.set(value)\n                elif kind == 'metric': render_metric(value)\n                elif kind == 'outcome':\n                    state['outcome']={'PASS':'测试通过','FAIL':'测试失败','CANCELLED':'已停止','WARNING':'测试完成 · 清理失败'}.get(value,value)\n                    bar.itemconfigure(fill,fill={'PASS':'#16a34a','FAIL':'#dc2626'}.get(value,'#d97706'))\n                    if value!='PASS':metrics['verify'].set('未全部通过')")
s=s.replace("elif kind == 'report': state['report'] = value", "elif kind == 'report': state['report'] = value;reportvar.set(value)")
s=s.replace("state['busy'] = False; status.set('操作结束，详见日志与报告')", "state['busy'] = False;status.set(state['outcome']);phasevar.set(state['outcome']);toggle_controls(False)")
s=s.replace("        root.after(150, poll)","        if state['busy'] and state['started'] is not None:\n            elapsed=int(time.monotonic()-state['started']);elapsedvar.set(f'已用时 {elapsed//60:02d}:{elapsed%60:02d}')\n        root.after(150, poll)")
s=s.replace("except Exception as e: write('设备识别失败：' + str(e))", "except Exception as e: show_error('设备识别失败：' + str(e))")
p.write_text(s,encoding='utf-8')
