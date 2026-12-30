#!/usr/bin/env python3
from ui.components.window_navigation import prepare_window_navigation
import tkinter as tk
import os
from pathlib import Path
import subprocess
from ui.components.custom_messagebox import show_info, show_error
from core.service_data import (
    LEGACY_SERVICE_DOMAINS, PROXY_DOMAINS, RETIRED_CATALOGUE_DOMAINS, SERVICE_CATEGORIES, iter_host_mappings,
)
from core.hosts_settings import hosts_domains, load_selection, render_hosts, selection_path, stage_selection
from ui.components.button_styler import create_hover_button
from ui.windows.sudo_password_window import SudoPasswordWindow
from core.dpi_utils import (
    geometry_resize_keep_position,
    place_toplevel_centered_on_parent,
    set_window_size_to_fit_content,
)
from core.tk_scale_lab_helpers import logical_ui_scale, warning_dialog_scale

OTHER_GROUPS = {
    'DeepL': ('deepl.com',),
    'ElevenLabs': ('elevenlabs.io', 'elevenreader.io'),
    'JetBrains': ('jetbrains.com', 'jetbrains.ai'),
    'Autodesk': ('autodesk.com',),
    'Proton Mail': ('proton.me', 'protonmail.com'),
    'Roblox': ('rbxcdn.com',),
    'Deezer': ('deezer.com',),
    'Netflix': ('netflix.com',),
}


class ServiceUnlockWindow:
    def __init__(self, parent):
        self.parent = parent
        self.window = None
        self.hosts_file = "/etc/hosts"

        # Переменные для чекбоксов сервисов
        self.service_vars = {}

        # Группируем домены по основным категориям
        self.main_categories = self.group_domains_by_main_category()

        # Создаем плоский словарь всех доменов с IP для быстрого доступа
        self.all_domains = self.create_all_domains_dict()

        # Загружаем существующие записи
        self.existing_entries = self.load_existing_entries()
        self.selection_file = selection_path()
        self.selection_error = None
        try:
            miscellaneous = {**self.main_categories.get('Другое', {}),
                             'Deezer': self.main_categories.get('Музыка', {}).get('Deezer', {})}
            previously_grouped = [name for name, entries in miscellaneous.items()
                                  if name in OTHER_GROUPS and self.existing_entries.intersection(entries)]
            self.saved_choices = load_selection(self.selection_file, previously_grouped=previously_grouped)
        except (OSError, ValueError) as error:
            self.saved_choices = None
            self.selection_error = str(error)


    def create_all_domains_dict(self):
        """Создает плоский словарь всех доменов с IP"""
        return PROXY_DOMAINS.copy()

    def group_domains_by_main_category(self):
        """Группирует домены по основным категориям"""
        console_names = {'console.anthropic.com', 'platform.claude.com'}
        claude = SERVICE_CATEGORIES['claude']
        other = SERVICE_CATEGORIES['other']
        grouped = {service: {d: ip for d, ip in other.items()
                             if any(d == suffix or d.endswith('.' + suffix) for suffix in suffixes)}
                   for service, suffixes in {**OTHER_GROUPS, 'Supercell': ('supercell.com',)}.items()}
        grouped_domains = set().union(*(entries.keys() for entries in grouped.values()))
        main_categories = {
            "Искусственный интеллект": {
                "ChatGPT": SERVICE_CATEGORIES["chatgpt"],
                "Gemini": SERVICE_CATEGORIES["gemini"],
                "Консоль Anthropic": {d: ip for d, ip in claude.items() if d in console_names},
                "Copilot": SERVICE_CATEGORIES["copilot"],
                "Grok": SERVICE_CATEGORIES["grok"],
            },
            "Соцсети": {
                "Telegram": SERVICE_CATEGORIES["telegram"],
                "Instagram": SERVICE_CATEGORIES["instagram"],
                "Facebook": SERVICE_CATEGORIES["facebook"],
                "TikTok": SERVICE_CATEGORIES["tiktok"],
                "Twitch": SERVICE_CATEGORIES["twitch"],
            },
            "Музыка": {
                "Spotify": SERVICE_CATEGORIES["spotify"],
                "SoundCloud": SERVICE_CATEGORIES["soundcloud"],
                "Deezer": grouped['Deezer'],
            },
            "Торрент": {
                "Rutracker": SERVICE_CATEGORIES["rutracker"],
                "Rutor": SERVICE_CATEGORIES["rutor"],
            },
            "Продуктивность": {
                "Notion": SERVICE_CATEGORIES["notion"],
            },
            "Discord": SERVICE_CATEGORIES["discord"],
            "Другое": {
                "Supercell": grouped['Supercell'],
                **{name: grouped[name] for name in OTHER_GROUPS if name != 'Deezer'},
                "Другое": {d: ip for d, ip in other.items() if d not in grouped_domains},
            },
        }
        # Empty retired categories remain in the data API for compatibility, but are not selectable.
        filtered = {}
        for name, content in main_categories.items():
            if name != 'Discord':
                content = {service: domains for service, domains in content.items() if domains}
            if content:
                filtered[name] = content
        return filtered

    def load_existing_entries(self):
        """Загружает существующие записи из файла /etc/hosts"""
        existing_entries = set()
        try:
            if os.path.exists(self.hosts_file):
                with open(self.hosts_file, 'r', encoding='utf-8') as f:
                    existing_entries = hosts_domains(f.read()) & self.all_domains.keys()
        except Exception as e:
            print(f"Ошибка чтения файла hosts: {e}")
        return existing_entries

    def service_is_selected(self, name, domains):
        stored = getattr(self, 'saved_choices', None)
        if stored is not None:
            return name in stored
        return any(domain in self.existing_entries for domain in domains)

    def create_hover_button(self, parent, text, command, **kwargs):
        """Создает кнопку в стиле главного меню с эффектом наведения"""
        return create_hover_button(parent, text, command, **kwargs)

    def _s(self, px: float) -> int:
        """Размер в пикселях (или условных pt) с учётом масштаба экрана."""
        f = getattr(self, "_ui_scale", 1.0)
        return max(1, int(round(float(px) * f)))

    def _font(self, family, size, weight=None):
        # Размеры окна/отступы — по warning_dialog_scale (Xft/env); шрифты — по logical_ui_scale,
        # иначе при 125%/150% двойной рост: Tk уже масштабирует DPI + мы умножали pt на 1.25/1.5.
        f = float(getattr(self, "_logical_scale", 1.0))
        s = max(8, int(round(float(size) * f)))
        if weight:
            return (family, s, weight)
        return (family, s)

    def create_main_category_frame(self, parent, category_name, category_content):
        """Создает фрейм для основной категории"""
        frame = tk.Frame(parent, bg='#182030', padx=10, pady=0)

        is_other_category = category_name == "Discord"

        # Фрейм для заголовка и чекбокса категории
        header_frame = tk.Frame(frame, bg='#182030')
        header_frame.pack(fill=tk.X, pady=(0, 0))

        # Подсчитываем сколько доменов уже выбрано для всей категории
        all_domains = []
        if is_other_category:
            # В плоской категории домены перечислены напрямую.
            all_domains = list(category_content.keys())
            spacer = tk.Label(
                header_frame,
                text="",
                font=self._font("Arial", 10),
                bg='#182030',
                width=1
            )
            spacer.pack(side=tk.LEFT, padx=(0, 8))

        else:
            # Для остальных категорий собираем все домены из подкатегорий
            for subcategory in category_content.values():
                all_domains.extend(list(subcategory.keys()))

        selected_count = sum(1 for domain in all_domains if domain in self.existing_entries)
        total_count = len(all_domains)

        # При расширении каталога сохраняем ранее включённые сервисы.
        if is_other_category:
            category_selected = self.service_is_selected(category_name, all_domains)
        else:
            services = [(name, domains) for name, domains in category_content.items() if domains]
            category_selected = bool(services) and all(
                self.service_is_selected(name, domains) for name, domains in services
            )
        category_var = tk.BooleanVar(value=category_selected)

        # Кнопка раскрытия нужна для вложенных сервисов.
        if not is_other_category:
            # Фрейм для содержимого (изначально скрыт)
            content_frame = tk.Frame(frame, bg='#182030')

            # Кнопка для раскрытия/скрытия содержимого
            toggle_button = tk.Label(
                header_frame,
                text="▼",
                font=self._font("Arial", 10),
                fg='#8e8e93',
                bg='#182030',
                cursor='hand2',
                width=1
            )
            toggle_button.bind("<Button-1>", lambda e, f=content_frame, b=toggle_button: self.toggle_content_frame(f, b))
            toggle_button.pack(side=tk.LEFT, padx=(0, 8))

        # Чекбокс основной категории
        category_check = tk.Checkbutton(
            header_frame,
            text=category_name,
            variable=category_var,
            font=self._font("Arial", 12, "bold"),
            fg='#0a84ff',
            bg='#182030',
            selectcolor='#182030',
            activebackground='#182030',
            activeforeground='#0a84ff',
            highlightthickness=0,
            command=lambda: self.toggle_category_content(category_name, is_other_category, category_content),
            cursor='hand2'
        )
        category_check.pack(side=tk.LEFT)

        # Метка с количеством доменов
        count_label = tk.Label(
            header_frame,
            text=f"({selected_count}/{total_count})",
            font=self._font("Arial", 10),
            fg='#8e8e93',
            bg='#182030'
        )
        count_label.pack(side=tk.LEFT, padx=(5, 0))

        # Сохраняем информацию о категории
        self.service_vars[category_name] = {
            'var': category_var,
            'is_other': is_other_category,
            'count_label': count_label,
            'all_domains': all_domains
        }

        if not is_other_category:
            # Для категорий с подкатегориями
            self.service_vars[category_name]['subcategories'] = {}
            self.service_vars[category_name]['content_frame'] = content_frame
            self.service_vars[category_name]['toggle_button'] = toggle_button

            # Создаем подкатегории (список сервисов)
            for subcategory_name, domains_dict in category_content.items():
                self.service_vars[category_name]['subcategories'][subcategory_name] = {
                    'domains': list(domains_dict.keys()),
                    'selected': sum(1 for domain in domains_dict.keys() if domain in self.existing_entries)
                }

                # Создаем чекбокс для подкатегории
                subcategory_frame = self.create_subcategory_checkbox(content_frame, category_name, subcategory_name, domains_dict)
                subcategory_frame.pack(fill=tk.X, pady=(5, 0), padx=(30, 0))
        else:
            # Для плоской категории достаточно одной галочки.
            self.service_vars[category_name]['selected'] = selected_count

        return frame

    def create_subcategory_checkbox(self, parent, category_name, subcategory_name, domains_dict):
        """Создает чекбокс для подкатегории (сервиса)"""
        frame = tk.Frame(parent, bg='#182030')

        domains = list(domains_dict.keys())
        selected_count = sum(1 for domain in domains if domain in self.existing_entries)
        total_count = len(domains)

        # Переменная для чекбокса подкатегории
        enabled = self.service_is_selected(subcategory_name, domains)
        subcategory_var = tk.BooleanVar(value=enabled)

        # Сохраняем переменную в структуре данных
        self.service_vars[category_name]['subcategories'][subcategory_name]['var'] = subcategory_var

        # Чекбокс подкатегории (сервиса)
        subcategory_check = tk.Checkbutton(
            frame,
            text="Остальные записи" if subcategory_name == "Другое" else subcategory_name,
            variable=subcategory_var,
            font=self._font("Arial", 11),
            fg='#34c759',
            bg='#182030',
            selectcolor='#182030',
            activebackground='#182030',
            activeforeground='#34c759',
            highlightthickness=0,
            command=lambda: self.update_category_count(category_name, subcategory_name),
            cursor='hand2'
        )
        subcategory_check.pack(side=tk.LEFT)

        # Метка с количеством доменов подкатегории
        sub_count_label = tk.Label(
            frame,
            text=f"({selected_count}/{total_count})",
            font=self._font("Arial", 9),
            fg='#8e8e93',
            bg='#182030'
        )
        sub_count_label.pack(side=tk.LEFT, padx=(5, 0))

        # Сохраняем ссылку на метку
        entry = self.service_vars[category_name]['subcategories'][subcategory_name]
        entry['count_label'] = sub_count_label

        return frame

    def toggle_content_frame(self, content_frame, toggle_button):
        """Раскрывает или скрывает фрейм с содержимым"""
        if content_frame.winfo_ismapped():
            content_frame.pack_forget()
            toggle_button.config(text='▼')
        else:
            content_frame.pack(fill=tk.X, pady=(5, 0))
            toggle_button.config(text='▲')

    def toggle_category_content(self, category_name, is_other, category_content):
        """Включает/выключает все содержимое категории"""
        category_info = self.service_vars.get(category_name)
        if category_info:
            state = category_info['var'].get()

            if is_other:
                # Для плоской категории обновляем только счётчик.
                selected_count = len(category_info['all_domains']) if state else 0
                category_info['count_label'].config(text=f"({selected_count}/{len(category_info['all_domains'])})")
                category_info['selected'] = selected_count
            else:
                # Для категорий с подкатегориями
                for subcategory_name, subcategory_info in category_info['subcategories'].items():
                    subcategory_info['var'].set(state)
                    selected_count = len(subcategory_info['domains']) if state else 0
                    subcategory_info['count_label'].config(text=f"({selected_count}/{len(subcategory_info['domains'])})")
                    subcategory_info['selected'] = selected_count

                # Обновляем счетчик категории
                self.update_category_total_count(category_name)

    def update_category_count(self, category_name, subcategory_name):
        """Обновляет счетчики после изменения состояния подкатегории"""
        category_info = self.service_vars.get(category_name)
        if category_info and not category_info['is_other']:
            subcategory_info = category_info['subcategories'].get(subcategory_name)
            if subcategory_info:
                # Получаем текущее состояние подкатегории
                state = subcategory_info['var'].get()
                selected_count = len(subcategory_info['domains']) if state else 0
                subcategory_info['count_label'].config(text=f"({selected_count}/{len(subcategory_info['domains'])})")
                subcategory_info['selected'] = selected_count

                # Обновляем общий счетчик категории
                self.update_category_total_count(category_name)

    def update_category_total_count(self, category_name):
        """Обновляет общий счетчик категории"""
        category_info = self.service_vars.get(category_name)
        if category_info and not category_info['is_other']:
            total_selected = 0
            total_domains = 0

            for subcategory_name, subcategory_info in category_info['subcategories'].items():
                total_domains += len(subcategory_info['domains'])
                total_selected += subcategory_info['selected']

            category_info['count_label'].config(text=f"({total_selected}/{total_domains})")

            # Галочка отражает выбор услуг, а счётчик — количество их записей.
            services = [service for service in category_info['subcategories'].values()
                        if service['domains']]
            category_info['var'].set(
                bool(services) and all(service['var'].get() for service in services)
            )

    def select_all(self):
        """Выбирает все сервисы и домены"""
        for category_name, category_info in self.service_vars.items():
            category_info['var'].set(True)
            self.toggle_category_content(category_name, category_info['is_other'], None)

    def deselect_all(self):
        """Снимает выделение со всех сервисов и доменов"""
        for category_name, category_info in self.service_vars.items():
            category_info['var'].set(False)
            self.toggle_category_content(category_name, category_info['is_other'], None)

    def collect_selection(self):
        choices = set()
        addresses = {}
        for name, category in self.service_vars.items():
            if category['is_other']:
                services = [(name, category, category['all_domains'])]
            else:
                services = [(name, service, service['domains'])
                            for name, service in category['subcategories'].items()]
            for name, service, domains in services:
                if service['var'].get() and domains:
                    choices.add(name)
                    addresses.update((d, self.all_domains[d]) for d in domains if d in self.all_domains)
        return choices, addresses

    def save_to_hosts(self):
        if getattr(self, 'selection_error', None):
            show_error(self.window, 'Выбор сервисов', self.selection_error)
            return
        self.confirm_save(*self.collect_selection())

    def confirm_save(self, choices, addresses, *, expected=None):
        entries = [f'{ip} {domain}' for domain, ip in iter_host_mappings(addresses)]

        def on_password_valid(password):
            self.save_hosts_with_password(password, entries, set(addresses), choices=choices, expected=expected)

        SudoPasswordWindow(self.window, on_password_valid=on_password_valid).run()

    def save_hosts_with_password(self, password, selected_entries, selected_domains, *, choices=None, expected=None):
        """Сохраняет файл hosts с использованием введенного пароля"""
        staged = None
        try:
            import subprocess
            import tempfile

            # 1. Читаем текущий /etc/hosts
            read_process = subprocess.Popen(
                ['sudo', '-S', 'cat', self.hosts_file],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True
            )
            original, stderr = read_process.communicate(input=password + '\n')

            if read_process.returncode != 0:
                show_error(self.window, "Ошибка", f"Не удалось прочитать файл hosts:\n{stderr}")
                return
            if expected is not None and original != expected:
                show_error(self.window, 'Изменился hosts', 'Файл изменился после проверки. Проверьте выбор заново.')
                return

            content = render_hosts(original, set(self.all_domains) | set(LEGACY_SERVICE_DOMAINS) | selected_domains,
                                   selected_entries, retired_domains=RETIRED_CATALOGUE_DOMAINS)
            if choices is not None:
                staged = stage_selection(self.selection_file, choices)

            # 4. Создаем временный файл
            with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', delete=False) as temp_file:
                temp_file.write(content)
                temp_path = temp_file.name

            try:
                # 5. Записываем обратно в /etc/hosts
                write_process = subprocess.Popen(
                    ['sudo', '-S', 'cp', temp_path, self.hosts_file],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True
                )
                _, stderr = write_process.communicate(input=password + '\n')

                if write_process.returncode == 0:
                    if staged is not None:
                        try:
                            staged.replace(self.selection_file)
                        except OSError:
                            if Path(self.hosts_file).read_text(encoding='utf-8') == content:
                                Path(temp_path).write_text(original, encoding='utf-8')
                                rollback = subprocess.run(['sudo', '-S', 'cp', temp_path, self.hosts_file],
                                                          input=password + '\n', capture_output=True, text=True)
                                if rollback.returncode:
                                    raise RuntimeError('Не сохранился выбор и не удалось вернуть прежний hosts.')
                            raise
                        self.saved_choices = choices
                    # Обновляем кеш существующих записей
                    self.existing_entries = selected_domains

                    # Показываем статистику
                    total_selected = len(selected_entries)

                    if total_selected > 0:
                        # Подсчитываем количество выбранных категорий
                        categories_selected = 0
                        for category_name, category_info in self.service_vars.items():
                            if category_info['var'].get():
                                categories_selected += 1

                        show_info(
                            self.window,
                            "Сохранение",
                            (
                                f"Данные успешно сохранены в {self.hosts_file}. "
                                f"Добавлено записей: {total_selected}. "
                                f"Выбранных категорий: {categories_selected}"
                            ),
                        )
                    else:
                        show_info(self.window, "Сохранение",
                                f"Все записи разблокировки удалены из {self.hosts_file}")

                    # Обновляем системный DNS кеш
                    self.update_dns_cache()
                else:
                    show_error(self.window, "Ошибка", f"Не удалось записать файл hosts:\n{stderr}")

            finally:
                # Удаляем временный файл
                try:
                    os.unlink(temp_path)
                except Exception:
                    pass

        except Exception as e:
            show_error(self.window, "Ошибка", f"Ошибка при сохранении: {e}")
        finally:
            if staged is not None:
                staged.unlink(missing_ok=True)

    def update_dns_cache(self):
        """Обновляет DNS кеш системы"""
        try:
            # Для Linux систем (systemd-resolved)
            if os.path.exists('/run/systemd/system'):
                result = subprocess.run(['resolvectl', 'flush-caches'],
                                     capture_output=True, text=True, timeout=10)
                if result.returncode == 0:
                    show_info(
                        self.window,
                        "Информация",
                        "Системный DNS кеш обновлён. Перезапустите браузер или приложение сервиса.",
                    )
                    return

            # Для систем с nscd
            if os.path.exists('/etc/nscd.conf'):
                result = subprocess.run(['nscd', '-i', 'hosts'],
                                     capture_output=True, text=True, timeout=10)
                if result.returncode == 0:
                    show_info(
                        self.window,
                        "Информация",
                        "Системный DNS кеш обновлён. Перезапустите браузер или приложение сервиса.",
                    )
                    return

            # Если не удалось обновить кеш
            show_info(
                self.window,
                "Информация",
                "Файл hosts обновлен. Для применения изменений может потребоваться перезагрузка или очистка DNS кеша.",
            )

        except Exception as e:
            print(f"Ошибка обновления DNS кеша: {e}")
            show_info(
                self.window,
                "Информация",
                "Файл hosts обновлен. Для применения изменений может потребоваться перезагрузка.",
            )

    def create_window(self):
        """Создает окно разблокировки сервисов"""
        self._ui_scale = warning_dialog_scale(self.parent)
        self._logical_scale = logical_ui_scale(self.parent)
        self.window = tk.Toplevel(self.parent)
        self.window.title("Разблокировка сервисов")
        self.window.configure(bg='#182030')
        try:
            self.window.wm_overrideredirect(False)
            # -toolwindow на Linux/Steam часто мешает перетаскиванию и даёт «прилипание» к краю.
        except tk.TclError:
            pass

        # Основной фрейм — без expand по Y (лог H3: winfo_reqheight раздувал окно до ~988 px высоты).
        main_frame = tk.Frame(self.window, bg='#182030', padx=10, pady=10)
        main_frame.pack(fill=tk.X)

        # Заголовок
        title_label = tk.Label(main_frame,
                               text="Разблокировка сервисов",
                               font=self._font("Arial", 14, "bold"),
                               fg='white',
                               bg='#182030')
        title_label.pack(anchor=tk.CENTER, pady=(0, 15))

        _wrap0 = max(200, self._s(380))
        # Описание
        desc_label = tk.Label(
            main_frame,
            text="Разверните категории и отметьте нужные сервисы.",
            font=self._font("Arial", 10),
            fg='#8e8e93',
            bg='#182030',
            justify=tk.CENTER,
            wraplength=_wrap0,
        )
        desc_label.pack(anchor=tk.CENTER, pady=(0, 0), fill=tk.X)

        desc_hint_label = tk.Label(
            main_frame,
            text="После изменения hosts откройте сайт заново",
            font=self._font("Arial", 10),
            fg='#ff9500',
            bg='#182030',
            justify=tk.CENTER,
            wraplength=_wrap0,
        )
        desc_hint_label.pack(anchor=tk.CENTER, pady=(0, 15), fill=tk.X)

        def _sync_service_unlock_wrap(_event=None):
            try:
                aw = max(main_frame.winfo_width(), 1)
                pad = self._s(40)
                wl = max(self._s(120), aw - pad)
                desc_label.config(wraplength=wl)
                desc_hint_label.config(wraplength=wl)
            except tk.TclError:
                pass

        main_frame.bind("<Configure>", lambda _e: _sync_service_unlock_wrap())
        self.window.after_idle(_sync_service_unlock_wrap)


        # Фрейм с прокруткой — высоту задаёт canvas, не expand на весь экран.
        canvas_frame = tk.Frame(main_frame, bg='#182030')
        canvas_frame.pack(fill=tk.X, pady=(0, 0))

        # Canvas со скроллом; полоса прокрутки скрыта — только колесо мыши / Button-4/5.
        canvas = tk.Canvas(
            canvas_frame,
            bg='#182030',
            highlightthickness=0,
            height=self._s(220),
        )
        scrollable_frame = tk.Frame(canvas, bg='#182030')

        scrollable_frame.bind(
            "<Configure>",
            lambda e: canvas.configure(scrollregion=canvas.bbox("all"))
        )

        _inner_w0 = max(self._s(440), 320)
        canvas_inner_id = canvas.create_window(
            (0, 0),
            window=scrollable_frame,
            anchor="nw",
            width=_inner_w0,
        )

        def _sync_canvas_inner_width(_event=None):
            try:
                self.window.update_idletasks()
                cfw = int(canvas_frame.winfo_width())
                cw_canvas = int(canvas.winfo_width())
                viewport = cfw - 4
                if viewport >= 48:
                    inner = viewport
                elif cw_canvas >= 48:
                    inner = cw_canvas - 4
                else:
                    return
                canvas.itemconfig(canvas_inner_id, width=inner)
            except tk.TclError:
                pass

        canvas.bind("<Configure>", lambda e: _sync_canvas_inner_width())
        canvas_frame.bind("<Configure>", lambda e: _sync_canvas_inner_width())

        # Функция для обработки колесика мыши
        def on_mouse_wheel(event):
            # Для Windows и macOS
            if event.num == 5 or event.delta == -120:
                canvas.yview_scroll(1, "units")
            if event.num == 4 or event.delta == 120:
                canvas.yview_scroll(-1, "units")

        # Привязываем колесико мыши
        self.window.bind("<MouseWheel>", on_mouse_wheel)
        self.window.bind("<Button-4>", on_mouse_wheel)
        self.window.bind("<Button-5>", on_mouse_wheel)

        canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        # Создаем фреймы для основных категорий
        for category_name, category_content in self.main_categories.items():
            category_frame = self.create_main_category_frame(scrollable_frame, category_name, category_content)
            category_frame.pack(fill=tk.X, pady=(0, 10))

        # ========== КНОПКИ ВНИЗУ ==========
        buttons_frame = tk.Frame(main_frame, bg='#182030')
        buttons_frame.pack(fill=tk.X, pady=(0, 0))

        # Контейнер для центрирования кнопок
        buttons_center_frame = tk.Frame(buttons_frame, bg='#182030')
        buttons_center_frame.pack()

        # Стиль кнопок
        button_style = {
            'font': self._font("Arial", 11),
            'bg': '#15354D',
            'fg': 'white',
            'bd': 0,
            'padx': self._s(20),
            'pady': self._s(8),
            'width': max(8, self._s(12)),
            'highlightthickness': 0,
            'cursor': 'hand2'
        }

        # Первая строка кнопок
        row1_frame = tk.Frame(buttons_center_frame, bg='#182030')
        row1_frame.pack(pady=(0, 10))

        # Кнопка "Выбрать все"
        select_all_btn = self.create_hover_button(
            row1_frame,
            text="Выбрать все",
            command=self.select_all,
            **button_style
        )
        select_all_btn.pack(side=tk.LEFT, padx=(0, 15))

        # Кнопка "Снять выделение"
        deselect_all_btn = self.create_hover_button(
            row1_frame,
            text="Снять выделение",
            command=self.deselect_all,
            **button_style
        )
        deselect_all_btn.pack(side=tk.LEFT)

        # Вторая строка кнопок
        row2_frame = tk.Frame(buttons_center_frame, bg='#182030')
        row2_frame.pack()

        # Кнопка "Сохранить"
        save_btn = self.create_hover_button(
            row2_frame,
            text="Сохранить",
            command=self.save_to_hosts,
            **button_style
        )
        save_btn.pack(side=tk.LEFT, padx=(0, 15))

        # Кнопка "Назад"
        back_btn = self.create_hover_button(
            row2_frame,
            text="Назад",
            command=self.window.destroy,
            **button_style
        )
        back_btn.pack(side=tk.LEFT)

        self.window.update_idletasks()
        try:
            self.window.minsize(1, 1)
        except tk.TclError:
            pass
        fw, fh = set_window_size_to_fit_content(
            self.window,
            min_width=max(360, self._s(400)),
            min_height=max(340, self._s(400)),
            margin_width=8,
            margin_height=12,
        )
        min_h = max(340, self._s(400))
        sh_scr = max(400, int(self.window.winfo_screenheight()))
        try:
            sh_fit = max(320, int(self.parent.winfo_screenheight()))
        except tk.TclError:
            sh_fit = sh_scr
        # Высота экрана по родителю (физический монитор), не по Toplevel — иначе max_h не сжимает fh.
        sh_fit = min(sh_fit, sh_scr)
        # Лог 150%: sh_fit=1080 при ui_scale=1.5 — дробный масштаб «съедает» рабочую область, Tk всё ещё отдаёт полный sh.
        if float(self._ui_scale) >= 1.4:
            sh_fit = max(
                320,
                min(
                    sh_fit,
                    int(round(float(sh_fit) / (float(self._ui_scale) / 1.1))),
                ),
            )
        vertical_margin = max(120, self._s(96))
        max_h_screen_fit = max(min_h, sh_fit - vertical_margin)
        # Не раздувать до почти полного экрана (лог: 537×988 при sh≈800+).
        max_h = max(min_h, min(int(sh_fit * 0.78), self._s(660), max_h_screen_fit))
        fh = max(min_h, min(int(fh), int(max_h)))
        self.window.update_idletasks()
        try:
            _req_h = int(self.window.winfo_reqheight())
        except tk.TclError:
            _req_h = int(fh)
        _room = max(int(min_h), int(sh_fit) - int(vertical_margin))
        # sh_fit может быть занижен; для анти-обрезания кнопок допускаем потолок по физической высоте экрана.
        try:
            _sh0 = max(int(sh_fit), int(self.window.winfo_screenheight()))
        except tk.TclError:
            _sh0 = int(sh_fit)
        _room_ext = max(_room, int(_sh0) - int(self._s(48)))
        if _req_h > int(fh) and _room_ext >= int(min_h):
            max_h = max(int(max_h), min(_req_h, _room_ext))
            # Раньше min(fh, max_h) не давал вырасти: при max_h↑ fh оставался заниженным (лог 150%: 648 при req 712).
            fh = max(min_h, min(max(int(fh), _req_h), int(max_h)))
            try:
                geometry_resize_keep_position(
                    self.window,
                    min(int(fw), int(self.window.winfo_screenwidth())),
                    fh,
                )
                self.window.update_idletasks()
            except tk.TclError:
                pass
        sw_scr = max(1, int(self.window.winfo_screenwidth()))
        final_w = min(int(fw), sw_scr)
        final_h = int(fh)
        try:
            self.window.resizable(False, False)
        except tk.TclError:
            pass
        try:
            geometry_resize_keep_position(self.window, final_w, final_h)
            self.window.update_idletasks()
        except tk.TclError:
            pass
        # Как у hostlist/dns/ipset: place_toplevel_centered_on_parent; размер — свой (скролл
        # раздувает winfo_reqheight, fit_toplevel_to_content был бы лишним).
        place_toplevel_centered_on_parent(
            self.window,
            self.parent,
            max(360, self._s(400)),
            max(340, self._s(400)),
            margin_width=8,
            margin_height=12,
            fixed_content_size=(final_w, final_h),
            immediate=True,
        )

        self.window.after_idle(_sync_canvas_inner_width)
        for _ms in (1, 50, 150, 400, 600):
            self.window.after(_ms, _sync_canvas_inner_width)

        return self.window

    def run(self):
        """Запускает окно разблокировки сервисов"""
        self.create_window()
        prepare_window_navigation(self.window)
        self.window.wait_window()
