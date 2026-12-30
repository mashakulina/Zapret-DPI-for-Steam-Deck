#!/usr/bin/env python3
from ui.components.window_navigation import prepare_window_navigation
import tkinter as tk
import subprocess
import ipaddress
import configparser
import re
import socket
import struct
from core.dns_data import DNS_SERVERS
from core.network_probe import query_dot
from ui.components.custom_messagebox import show_info, show_error, ask_yesno
from ui.components.button_styler import create_hover_button
from ui.windows.sudo_password_window import SudoPasswordWindow
from core.dpi_utils import place_toplevel_centered_on_parent

class DNSSettingsWindow:
    def __init__(self, parent):
        self.parent = parent
        self.window = None

        self.dns_servers = dict(DNS_SERVERS)

        # Переменные для чекбоксов
        self.dns_vars = {}
        for dns_name in self.dns_servers.keys():
            self.dns_vars[dns_name] = tk.BooleanVar(value=False)

        # Переменные для пользовательских DNS
        self.custom_primary_var = tk.StringVar()
        self.custom_secondary_var = tk.StringVar()

        # Текущее активное подключение
        self.active_connection = None
        self.active_uuid = None
        self.active_device = None

    def create_hover_button(self, parent, text, command, **kwargs):
        """Создает кнопку в стиле главного меню с эффектом наведения"""
        return create_hover_button(parent, text, command, **kwargs)

    def find_active_wifi(self):
        """Выбрать основное физическое подключение; VPN и loopback не изменяем."""
        self.active_connection = self.active_uuid = self.active_device = None
        try:
            result = subprocess.run(
                ['nmcli', '-t', '--escape', 'no', '-f', 'UUID,TYPE,DEVICE',
                 'connection', 'show', '--active'],
                capture_output=True, text=True, timeout=10, check=True,
            )
            candidates = []
            for line in result.stdout.splitlines():
                parts = line.split(':', 2)
                if len(parts) != 3 or parts[1] not in ('802-11-wireless', '802-3-ethernet'):
                    continue
                uuid, _, device = parts
                default = subprocess.run(
                    ['nmcli', '-g', 'GENERAL.DEFAULT', 'connection', 'show', 'uuid', uuid],
                    capture_output=True, text=True, timeout=10, check=True,
                )
                candidates.append((default.stdout.strip() == 'yes', uuid, device))
            if not candidates:
                return None
            _, uuid, device = max(candidates, key=lambda item: item[0])
            name = subprocess.run(
                ['nmcli', '--escape', 'no', '-g', 'connection.id', 'connection', 'show', 'uuid', uuid],
                capture_output=True, text=True, timeout=10, check=True,
            )
            self.active_uuid, self.active_device = uuid, device
            self.active_connection = name.stdout.strip()
            return self.active_connection
        except (OSError, subprocess.SubprocessError) as error:
            print(f"Ошибка поиска активного подключения: {error}")
            return None

    def get_current_dns_settings(self):
        """DHCP определяется по профилю NM, а не по флагу DefaultRoute resolved."""
        if not self.active_uuid and not self.find_active_wifi():
            return None
        try:
            result = subprocess.run(
                ['nmcli', '--escape', 'no', '-g',
                 'ipv4.dns,ipv6.dns,ipv4.ignore-auto-dns,ipv6.ignore-auto-dns,connection.dns-over-tls',
                 'connection', 'show', 'uuid', self.active_uuid],
                capture_output=True, text=True, timeout=10, check=True,
            )
            dns4, dns6, ignore4, ignore6, tls = result.stdout.splitlines()
            encrypted = tls in ('yes', '2', '2 (yes)')
            servers = (dns4 + ' ' + dns6).replace(',', ' ').split()
            return {'current_dns': ' '.join(servers),
                    'is_auto_dns': not servers and ignore4 == ignore6 == 'no' and not encrypted,
                    'dns_over_tls': encrypted}
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            print(f"Ошибка получения настроек DNS: {error}")
            return None

    def validate_ip_address(self, ip_str):
        if not ip_str:
            return True, ""
        try:
            ipaddress.ip_address(ip_str)
            return True, ""
        except ValueError:
            return False, "Некорректный формат IP адреса"

    def _apply_profile_dns(self, dns_servers, password, *, tls_hostname=None):
        if not self.active_uuid:
            show_error(self.window, "Ошибка", "Не найдено активное подключение")
            return False
        try:
            addresses = [ipaddress.ip_address(ip) for ip in dns_servers.split()]
            suffix = '#' + tls_hostname if tls_hostname else ''
            dns4 = ' '.join(str(ip) + suffix for ip in addresses if ip.version == 4)
            dns6 = ' '.join(str(ip) + suffix for ip in addresses if ip.version == 6)
            ignore_auto = 'yes' if addresses else 'no'
            commands = [
                ['nmcli', 'connection', 'modify', 'uuid', self.active_uuid,
                 'ipv4.dns', dns4, 'ipv6.dns', dns6,
                 'ipv4.ignore-auto-dns', ignore_auto, 'ipv6.ignore-auto-dns', ignore_auto,
                 'connection.dns-over-tls', 'yes' if tls_hostname else ('no' if addresses else 'default')],
                ['nmcli', 'connection', 'up', 'uuid', self.active_uuid],
            ]
            for command in commands:
                result = subprocess.run(
                    ['sudo', '-S', '--'] + command, input=password + '\n',
                    capture_output=True, text=True, timeout=60,
                )
                if result.returncode:
                    show_error(self.window, "Ошибка",
                               f"Не удалось применить DNS ({command[2]}):\n{result.stderr}")
                    return False
            # NM сам передаёт DNS в resolved. Ручной revert после up стирал эти настройки.
            try:
                subprocess.run(['resolvectl', 'flush-caches'],
                               capture_output=True, text=True, timeout=10)
            except (OSError, subprocess.SubprocessError):
                pass
            return True
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            show_error(self.window, "Ошибка", f"Ошибка применения DNS: {error}")
            return False

    def set_dot_dns(self, hostname, password):
        """Use a persistent NM profile with strict TLS and certificate hostname verification."""
        try:
            version = subprocess.run(['nmcli', '--version'], capture_output=True, text=True,
                                     timeout=10, check=True)
            match = re.search(r'(\d+)\.(\d+)', version.stdout)
            if not match or tuple(map(int, match.groups())) < (1, 42):
                raise ValueError('Для DNS-over-TLS нужен NetworkManager 1.42 или новее.')
            config = subprocess.run(['NetworkManager', '--print-config'], capture_output=True,
                                    text=True, timeout=10, check=True)
            parser = configparser.ConfigParser(strict=False)
            parser.read_string(config.stdout)
            if parser.get('main', 'dns', fallback='') != 'systemd-resolved':
                raise ValueError('Для этого пресета требуется DNS backend systemd-resolved в NetworkManager.')
            subprocess.run(['systemctl', 'is-active', '--quiet', 'systemd-resolved'],
                           capture_output=True, timeout=10, check=True)
            # Bootstrap is repeated on each apply; IPs from an old website are not pinned forever.
            addresses = sorted({item[4][0] for item in socket.getaddrinfo(
                hostname, 853, family=socket.AF_INET, type=socket.SOCK_STREAM)})
            if not addresses:
                raise ValueError(f'Не удалось найти адреса {hostname}')
            # Confirm a real DNS reply over authenticated TLS before changing the profile.
            verified = []
            for address in addresses:
                try:
                    reply = query_dot(hostname, address=address)
                    if reply['rcode'] == 0 and reply['addresses']:
                        verified.append(address)
                except (OSError, ValueError, struct.error):
                    continue
            if not verified:
                raise ValueError('DNS-over-TLS не вернул адреса контрольного домена.')
            return self._apply_profile_dns(' '.join(verified), password, tls_hostname=hostname)
        except (OSError, ValueError, struct.error, configparser.Error, subprocess.SubprocessError) as error:
            show_error(self.window, "Ошибка DNS-over-TLS", str(error))
            return False

    def reset_to_auto(self, password):
        return self._apply_profile_dns('', password)

    def set_custom_dns(self, dns_servers, password):
        return self._apply_profile_dns(dns_servers, password)

    def on_dns_selected(self, selected_dns):
        """Обработчик выбора DNS"""
        # Снимаем все остальные чекбоксы
        for dns_name, var in self.dns_vars.items():
            if dns_name != selected_dns:
                var.set(False)

    def apply_dns_settings(self):
        """Применить выбранные настройки DNS"""
        # Проверяем активное подключение
        self.find_active_wifi()
        if not self.active_connection:
            show_error(
                self.window,
                "Ошибка",
                "Не найдено активное подключение Wi-Fi или Ethernet.",
            )
            return

        # Получаем значения из полей ввода
        custom_primary = self.custom_primary_var.get().strip()
        custom_secondary = self.custom_secondary_var.get().strip()

        # Проверяем, является ли текст примером
        def is_example_text(text):
            return text.startswith("Пример:")

        # Определяем, используется ли пользовательский DNS
        using_custom_dns = (custom_primary and not is_example_text(custom_primary))

        # Определяем, какой DNS выбран через чекбоксы
        selected_dns = None
        for dns_name, var in self.dns_vars.items():
            if dns_name == "Автоматический":
                continue  # Игнорируем "Автоматический" как пресет
            if var.get():
                selected_dns = dns_name
                break

        # Если используется пользовательский DNS
        if using_custom_dns:
            print(f"Используется пользовательский DNS: основной={custom_primary}, дополнительный={custom_secondary}")

            # Проверяем основной DNS
            is_valid, error_msg = self.validate_ip_address(custom_primary)
            if not is_valid:
                show_error(self.window, "Ошибка",
                        f"Некорректный основной DNS: {error_msg}")
                return

            # Проверяем дополнительный DNS, если он введен и не является примером
            if custom_secondary and not is_example_text(custom_secondary):
                is_valid, error_msg = self.validate_ip_address(custom_secondary)
                if not is_valid:
                    show_error(self.window, "Ошибка",
                            f"Некорректный дополнительный DNS: {error_msg}")
                    return

            # Формируем строку DNS серверов
            if custom_secondary and not is_example_text(custom_secondary):
                dns_servers = f"{custom_primary} {custom_secondary}"
            else:
                dns_servers = custom_primary

            # Если есть выбранный чекбокс - сбрасываем его
            if selected_dns:
                print(f"Чекбокс '{selected_dns}' игнорируется, так как введен пользовательский DNS")
                self.dns_vars[selected_dns].set(False)

            # Пользовательский DNS всегда имеет приоритет
            def on_password_valid(password):
                """Callback функция, вызываемая после успешного ввода пароля"""
                if self.set_custom_dns(dns_servers, password):
                    show_info(
                        self.window,
                        "Успех",
                        (
                            f"Пользовательские DNS успешно применены. "
                            f"Подключение: {self.active_connection}. DNS: {dns_servers}"
                        ),
                    )
                    # Закрываем окно после успешного применения
                    self.window.destroy()

        # Если используется чекбокс (пресет)
        elif selected_dns:
            dns_servers = self.dns_servers[selected_dns]
            dns_display = f"{selected_dns} ({dns_servers})"
            print(f"Используется пресет DNS: {selected_dns}")

            def on_password_valid(password):
                """Callback функция, вызываемая после успешного ввода пароля"""
                if (self.set_dot_dns(dns_servers, password) if selected_dns == 'Comss DNS (DoT)'
                        else self.set_custom_dns(dns_servers, password)):
                    # Показываем сообщение и ждем, пока пользователь нажмет OK
                    show_info(
                        self.window,
                        "Успех",
                        (
                            f"Пользовательские DNS успешно применены. "
                            f"Подключение: {self.active_connection}. DNS: {dns_servers}"
                        ),
                    )
                    # Закрываем окно после того, как пользователь нажал OK
                    self.window.destroy()

        # Если выбрано "Автоматический" (сброс)
        elif self.dns_vars["Автоматический"].get():
            print("Выбран сброс на автоматические DNS")

            def on_password_valid(password):
                """Callback функция, вызываемая после успешного ввода пароля"""
                if self.reset_to_auto(password):
                    show_info(
                        self.window,
                        "Успех",
                        (
                            f"DNS сброшены на автоматические (DHCP). "
                            f"Подключение: {self.active_connection}"
                        ),
                    )
                    # Закрываем окно после успешного применения
                    self.window.destroy()

        # Если ничего не выбрано
        else:
            # Проверяем, если пользователь пытался ввести DNS, но оставил пример
            if custom_primary and is_example_text(custom_primary):
                show_error(
                    self.window,
                    "Ошибка",
                    (
                        "Введите реальный DNS адрес в поле «Основной» "
                        "или выберите один из предложенных DNS серверов."
                    ),
                )
            else:
                show_error(self.window, "Ошибка", "Не выбран ни один DNS сервер")
            return

        # Открываем окно ввода пароля
        password_window = SudoPasswordWindow(
            self.window,
            on_password_valid=on_password_valid
        )
        password_window.run()

    def create_dns_group(self, parent, group_name, dns_list):
        """Создает группу чекбоксов DNS"""
        group_frame = tk.Frame(parent, bg='#182030')
        group_frame.pack(fill=tk.X, pady=(8, 0))

        # Заголовок группы
        title_label = tk.Label(
            group_frame,
            text=group_name,
            font=("Arial", 11, "bold"),
            fg='#0a84ff',
            bg='#182030'
        )
        title_label.pack(anchor=tk.W, pady=(0, 0))

        # Создаем чекбоксы
        for dns_name in dns_list:
            if dns_name in self.dns_vars:
                # Используем Frame с grid для выравнивания в две колонки
                check_frame = tk.Frame(group_frame, bg='#182030')
                check_frame.pack(fill=tk.X, pady=1)

                # Настраиваем grid для двух колонок
                check_frame.columnconfigure(0, weight=1)  # Колонка для чекбокса
                check_frame.columnconfigure(1, weight=0)  # Колонка для DNS адресов

                check = tk.Checkbutton(
                    check_frame,
                    text=dns_name,
                    variable=self.dns_vars[dns_name],
                    font=("Arial", 10),
                    fg='white',
                    bg='#182030',
                    selectcolor='#182030',
                    activebackground='#182030',
                    activeforeground='white',
                    highlightthickness=0,
                    cursor='hand2',
                    command=lambda dn=dns_name: self.on_dns_selected(dn)
                )
                check.grid(row=0, column=0, sticky=tk.W)

                # Подпись с адресами
                if dns_name in self.dns_servers and self.dns_servers[dns_name]:
                    # Разбиваем DNS адреса на строки для красивого отображения
                    dns_values = self.dns_servers[dns_name].split()
                    if len(dns_values) == 2:
                        # Один адрес - отображаем красиво
                        addr_text = f"{dns_values[0]:<15}"
                    else:
                        # Один или более адресов
                        addr_text = self.dns_servers[dns_name]

                    addr_label = tk.Label(
                        check_frame,
                        text=addr_text,
                        font=("Courier", 9),  # monospace для равного отступа
                        fg='white',
                        bg='#182030',
                        anchor=tk.W
                    )
                    addr_label.grid(row=0, column=1, sticky=tk.W, padx=(20, 0))

        return group_frame

    def create_window(self):
        """Создает окно настроек DNS"""
        self.window = tk.Toplevel(self.parent)
        self.window.title("Настройки DNS")
        self.window.configure(bg='#182030')

        # Основной фрейм
        main_frame = tk.Frame(self.window, bg='#182030')
        main_frame.pack(fill=tk.BOTH, expand=True)

        # Canvas для прокрутки
        canvas = tk.Canvas(main_frame, bg='#182030', highlightthickness=0)
        scrollable_frame = tk.Frame(canvas, bg='#182030')

        scrollable_frame.bind(
            "<Configure>",
            lambda e: canvas.configure(scrollregion=canvas.bbox("all"))
        )

        _canvas_inner_id = canvas.create_window((0, 0), window=scrollable_frame, anchor="nw")

        def _on_canvas_configure(event):
            cw = int(event.width)
            if cw > 0:
                canvas.itemconfig(_canvas_inner_id, width=cw)

        canvas.bind("<Configure>", _on_canvas_configure)

        canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        # Привязываем колесико мыши
        def on_mouse_wheel(event):
            canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")

        self.window.bind("<MouseWheel>", on_mouse_wheel)

        # Внутренний фрейм с отступами
        inner_frame = tk.Frame(scrollable_frame, bg='#182030', padx=20, pady=20)
        inner_frame.pack(fill=tk.BOTH, expand=True)

        # Заголовок
        title_label = tk.Label(
            inner_frame,
            text="Настройки DNS",
            font=("Arial", 14, "bold"),
            fg='white',
            bg='#182030'
        )
        title_label.pack(anchor=tk.CENTER, pady=(0, 15))

        # Информация о текущем подключении
        self.find_active_wifi()
        conn_info = f"Текущее подключение: {self.active_connection if self.active_connection else 'Не найдено'}"

        conn_label = tk.Label(
            inner_frame,
            text=conn_info,
            font=("Arial", 10),
            fg='#8e8e93',
            bg='#182030'
        )
        conn_label.pack(anchor=tk.W)

        # ========== ГРУППЫ DNS ==========

        # Автоматический
        self.create_dns_group(inner_frame, "Автоматический", ["Автоматический"])

        # Популярные
        self.create_dns_group(inner_frame, "Популярные",
                            ["Cloudflare", "Google", "Dns.SB"])

        # Безопасные
        self.create_dns_group(inner_frame, "Безопасные",
                            ["Quad9", "AdGuard"])

        # Для работы с ИИ
        self.create_dns_group(inner_frame, "Специальные DNS",
                            ["GeoHide DNS", "Malw DNS", "Comss DNS (DoT)"])

        # Пользовательский DNS
        custom_group = tk.Frame(inner_frame, bg='#182030')
        custom_group.pack(fill=tk.X, pady=(8, 0))

        custom_title = tk.Label(
            custom_group,
            text="Пользовательский DNS",
            font=("Arial", 11, "bold"),
            fg='#0a84ff',
            bg='#182030'
        )
        custom_title.pack(anchor=tk.W, pady=(0, 0))

        # Фрейм для полей ввода
        input_frame = tk.Frame(custom_group, bg='#182030')
        input_frame.pack(fill=tk.X)

        # Основной DNS
        primary_frame = tk.Frame(input_frame, bg='#182030')
        primary_frame.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 10))

        primary_label = tk.Label(
            primary_frame,
            text="Основной:",
            font=("Arial", 10),
            fg='white',
            bg='#182030'
        )
        primary_label.pack(anchor=tk.W, pady=(0, 5))

        self.custom_primary_var = tk.StringVar()
        self.primary_entry = tk.Entry(
            primary_frame,
            textvariable=self.custom_primary_var,
            font=("Arial", 10),
            bg='#1a1a2e',
            fg='#8e8e93',  # Серый цвет по умолчанию для примера
            insertbackground='white',
            highlightthickness=0,
            width=20
        )
        self.primary_entry.pack(fill=tk.X)

        # Функции для обработки примеров
        def setup_entry_with_example(entry, var, example_text):
            """Настраивает поле ввода с примером"""
            var.set(example_text)

            def on_focus_in(event):
                current_text = var.get()
                if current_text == example_text:
                    entry.delete(0, tk.END)
                    entry.config(fg='white')

            def on_focus_out(event):
                current_text = var.get().strip()
                if not current_text:
                    var.set(example_text)
                    entry.config(fg='#8e8e93')

            entry.bind('<FocusIn>', on_focus_in)
            entry.bind('<FocusOut>', on_focus_out)

        # Настраиваем поле основного DNS с примером
        setup_entry_with_example(self.primary_entry, self.custom_primary_var, "Пример: 8.8.8.8")

        # Дополнительный DNS
        secondary_frame = tk.Frame(input_frame, bg='#182030')
        secondary_frame.pack(side=tk.LEFT, fill=tk.X, expand=True)

        secondary_label = tk.Label(
            secondary_frame,
            text="Дополнительный:",
            font=("Arial", 10),
            fg='white',
            bg='#182030'
        )
        secondary_label.pack(anchor=tk.W, pady=(0, 5))

        self.custom_secondary_var = tk.StringVar()
        self.secondary_entry = tk.Entry(
            secondary_frame,
            textvariable=self.custom_secondary_var,
            font=("Arial", 10),
            bg='#1a1a2e',
            fg='#8e8e93',  # Серый цвет по умолчанию для примера
            insertbackground='white',
            highlightthickness=0,
            width=20
        )
        self.secondary_entry.pack(fill=tk.X)

        # Настраиваем поле дополнительного DNS с примером
        setup_entry_with_example(self.secondary_entry, self.custom_secondary_var, "Пример: 8.8.4.4")

        # ========== КНОПКИ ==========
        buttons_frame = tk.Frame(inner_frame, bg='#182030')
        buttons_frame.pack(fill=tk.X, pady=(20, 0))

        buttons_center_frame = tk.Frame(buttons_frame, bg='#182030')
        buttons_center_frame.pack()


        # Стиль кнопок
        button_style = {
            'font': ('Arial', 11),
            'bg': '#15354D',
            'fg': 'white',
            'bd': 0,
            'padx': 20,
            'pady': 8,
            'width': 12,
            'highlightthickness': 0,
            'cursor': 'hand2'
        }

        # Кнопка "Применить"
        apply_btn = self.create_hover_button(
            buttons_center_frame,
            text="Применить",
            command=self.apply_dns_settings,
            **button_style
        )
        apply_btn.pack(side=tk.LEFT, padx=(0, 15))

        # Кнопка "Назад"
        back_btn = self.create_hover_button(
            buttons_center_frame,
            text="Назад",
            command=self.window.destroy,
            **button_style
        )
        back_btn.pack(side=tk.LEFT)

        # Загружаем текущие настройки DNS
        self.load_current_settings()

        # У Toplevel с Canvas winfo_reqheight() окна занижен (канва не «тянет» высоту контента),
        # fit_toplevel_to_content даёт низкое окно (~400 px). Размер клиентской области считаем
        # по scrollable_frame — как у service_unlock с fixed_content_size в dpi_utils.
        min_w, min_h = 340, 400
        margin_w, margin_h = 8, 12
        try:
            self.window.update_idletasks()
        except tk.TclError:
            pass
        try:
            measure_w = max(min_w, int(scrollable_frame.winfo_reqwidth()))
            canvas.itemconfig(_canvas_inner_id, width=measure_w)
            self.window.update_idletasks()
            iw = int(scrollable_frame.winfo_reqwidth())
            ih = int(scrollable_frame.winfo_reqheight())
        except tk.TclError:
            iw, ih = min_w, min_h
        sw = max(1, int(self.window.winfo_screenwidth()))
        sh = max(1, int(self.window.winfo_screenheight()))
        cw = max(min_w, iw)
        fw = min(sw, max(min_w, cw + margin_w))
        fh = min(sh, max(min_h, ih + margin_h))
        try:
            self.window.minsize(min_w, min_h)
            self.window.resizable(True, True)
        except tk.TclError:
            pass
        place_toplevel_centered_on_parent(
            self.window,
            self.parent,
            min_width=min_w,
            min_height=min_h,
            margin_width=margin_w,
            margin_height=margin_h,
            fixed_content_size=(fw, fh),
            immediate=True,
        )
        return self.window

    def set_entry_text_with_color(self, entry_widget, text_var, text):
        """Устанавливает текст в поле ввода с правильным цветом"""
        if text == "Пример: 8.8.8.8" or text == "Пример: 8.8.4.4":
            text_var.set(text)
            entry_widget.config(fg='#8e8e93')  # Серый для примера
        elif text:
            text_var.set(text)
            entry_widget.config(fg='white')    # Белый для реальных данных
        else:
            # Если текст пустой, устанавливаем пример
            if text_var == self.custom_primary_var:
                default_example = "Пример: 8.8.8.8"
            else:
                default_example = "Пример: 8.8.4.4"

            text_var.set(default_example)
            entry_widget.config(fg='#8e8e93')

    def get_current_dns_servers(self):
        settings = self.get_current_dns_settings()
        return settings['current_dns'] if settings else ''

    def load_current_settings(self):
        """Загружает текущие настройки DNS и устанавливает соответствующий чекбокс"""
        try:
            # Получаем текущие DNS серверы
            settings = self.get_current_dns_settings()
            current_dns = settings['current_dns'] if settings else ''

            print(f"Текущие DNS: '{current_dns}'")

            # Сначала очищаем все чекбоксы
            for dns_name, var in self.dns_vars.items():
                var.set(False)

            # Очищаем поля ввода, устанавливая примеры
            self.set_entry_text_with_color(self.primary_entry, self.custom_primary_var, "")
            self.set_entry_text_with_color(self.secondary_entry, self.custom_secondary_var, "")

            # Если есть DNS - ищем совпадение с пресетами
            if settings and settings['is_auto_dns']:
                self.dns_vars["Автоматический"].set(True)
            elif current_dns:
                for dns_name, dns_value in self.dns_servers.items():
                    if dns_name == "Автоматический":
                        continue  # Пропускаем "Автоматический"

                    matches_dot = (dns_name == 'Comss DNS (DoT)' and settings['dns_over_tls']
                                   and all(ip.endswith('#dns.comss.one') for ip in current_dns.split()))
                    if matches_dot or (dns_value and current_dns == dns_value and not settings['dns_over_tls']):
                        print(f"Найден пресет: {dns_name} = {dns_value}")
                        self.dns_vars[dns_name].set(True)
                        break
            else:
                # Если DNS пустые - оставляем все чекбоксы снятыми
                print("Нет DNS серверов")

        except Exception as e:
            print(f"Ошибка загрузки текущих настроек: {e}")
            import traceback
            traceback.print_exc()

    def run(self):
        """Запускает окно настроек DNS"""
        self.create_window()
        prepare_window_navigation(self.window)
        self.window.wait_window()
