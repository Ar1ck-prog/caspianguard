/*
 * CaspianGuard AI — программа для REV Control Hub (OnBot Java / Android Studio, FTC SDK 9+).
 *
 * Что делает:
 *   - принимает команды "мозга" (ПК на берегу или Raspberry Pi) по Wi-Fi, UDP-порт 4210;
 *   - крутит два мотора REV HD Hex: конфигурация робота "left" (порт 0) и "right" (порт 1),
 *     и мотор конвейера "collector" (порт 2, необязательно);
 *   - если команды не приходят дольше 1 секунды — моторы СТОП (failsafe);
 *   - раз в 0,5 с отвечает статусом тому, кто прислал последнюю команду;
 *   - тревога "человек в воде": светодиод хаба мигает красным, геймпад вибрирует, крупная надпись
 *     на экране Driver Station.
 *
 * ОСНОВНАЯ СХЕМА: моторы на хабе, датчики на ESP32 (firmware/esp32), Raspberry Pi шлёт команды по Wi-Fi хаба.
 * Протокол тот же, что у ESP32 (см. vision/protocol.py):
 *   M,<-100..100>,<-100..100>   моторы    C,<0|1> сборщик    L,<0..100> свет (у хаба нет — игнорируем)    S стоп
 *   (старый вид M,L60,R40 и A,<0|1> тревога тоже понимаем)
 *   ответ раз в 0,5 с: T,nan,nan,0,nan,nan,<напряжение аккумулятора хаба>
 *
 * Ручное управление (страховка): ДЕРЖИ левый бампер (LB) на геймпаде 1 — лодка слушается
 * стиков (левый стик = левый мотор, правый стик = правый мотор), команды по Wi-Fi игнорируются.
 * Кнопка STOP на Driver Station останавливает всё мгновенно.
 */
package org.firstinspires.ftc.teamcode;

import com.qualcomm.hardware.lynx.LynxModule;
import com.qualcomm.robotcore.eventloop.opmode.LinearOpMode;
import com.qualcomm.robotcore.eventloop.opmode.TeleOp;
import com.qualcomm.robotcore.hardware.DcMotor;
import com.qualcomm.robotcore.hardware.DcMotorSimple;
import com.qualcomm.robotcore.hardware.VoltageSensor;

import java.net.DatagramPacket;
import java.net.DatagramSocket;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.net.SocketTimeoutException;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.util.List;

@TeleOp(name = "CaspianGuard", group = "CaspianGuard")
public class CaspianGuardBoat extends LinearOpMode {

    // ======================= НАСТРОЙКИ =======================
    static final int PORT = 4210;              // UDP-порт (как motor_link.udp_port в config.yaml)
    static final long FAILSAFE_MS = 1000;      // нет команд дольше — стоп
    static final long STATUS_MS = 500;         // как часто отвечать статусом
    static final double RAMP_PER_S = 2.0;      // плавность: 2.0 = от 0 до полного хода за 0,5 с
    static final double MAX_POWER = 1.0;       // ограничение мощности (0.6 = не больше 60%)
    static final boolean REVERSE_LEFT = false; // лодка едет назад вместо вперёд — поменяй true/false
    static final boolean REVERSE_RIGHT = true; // моторы стоят зеркально, поэтому один обычно развёрнут
    static final double COLLECTOR_POWER = 0.8; // если на хабе есть мотор/серво "collector"
    // =========================================================

    private int targetL = 0, targetR = 0;      // что просит "мозг", -100..100
    private double curL = 0, curR = 0;         // что сейчас на моторах (с учётом плавности), -1..1
    private boolean collectorOn = false, alarmOn = false, failsafe = true;
    private long lastCmdMs = 0;
    private long packets = 0, badLines = 0;
    private InetAddress replyAddr = null;
    private int replyPort = 0;

    @Override
    public void runOpMode() throws InterruptedException {
        try {
            runBoat();
        } catch (IOException e) {
            // Не удалось открыть сетевой порт (например, запущены две копии программы)
            telemetry.addLine("ОШИБКА СЕТИ: " + e.getMessage());
            telemetry.addLine("Нажми STOP и запусти программу снова.");
            telemetry.update();
            while (!isStopRequested()) sleep(100);
        }
    }

    private void runBoat() throws IOException, InterruptedException {
        DcMotor left = hardwareMap.get(DcMotor.class, "left");
        DcMotor right = hardwareMap.get(DcMotor.class, "right");
        for (DcMotor m : new DcMotor[]{left, right}) {
            m.setMode(DcMotor.RunMode.RUN_WITHOUT_ENCODER);
            m.setZeroPowerBehavior(DcMotor.ZeroPowerBehavior.BRAKE);
            m.setPower(0);
        }
        left.setDirection(REVERSE_LEFT ? DcMotorSimple.Direction.REVERSE : DcMotorSimple.Direction.FORWARD);
        right.setDirection(REVERSE_RIGHT ? DcMotorSimple.Direction.REVERSE : DcMotorSimple.Direction.FORWARD);
        // Сборщик на хабе необязателен (конвейер может крутить LEGO SPIKE отдельно)
        DcMotorSimple collector = hardwareMap.tryGet(DcMotorSimple.class, "collector");
        List<LynxModule> hubs = hardwareMap.getAll(LynxModule.class);
        List<VoltageSensor> batteries = hardwareMap.getAll(VoltageSensor.class);

        DatagramSocket sock = new DatagramSocket(null);
        try {
            sock.setReuseAddress(true);
            sock.bind(new InetSocketAddress(PORT));
            sock.setSoTimeout(15);
            byte[] buf = new byte[512];

            telemetry.addLine("CaspianGuard готов. UDP-порт " + PORT);
            telemetry.addLine("Нажми START (▶). Ручное управление: держи LB + стики.");
            telemetry.addData("Сборщик на хабе", collector != null ? "есть" : "нет (добавь мотор collector в порт 2)");
            telemetry.update();
            waitForStart();

            long lastLoop = System.currentTimeMillis();
            long lastStatus = 0, lastTelemetry = 0, lastRumble = 0;

            while (opModeIsActive()) {
                // 1) Принять все пришедшие пакеты
                try {
                    DatagramPacket p = new DatagramPacket(buf, buf.length);
                    sock.receive(p);
                    packets++;
                    replyAddr = p.getAddress();
                    replyPort = p.getPort();
                    String text = new String(p.getData(), 0, p.getLength(), StandardCharsets.US_ASCII);
                    for (String line : text.split("\n")) handleLine(line.trim());
                } catch (SocketTimeoutException ignored) {
                    // за 15 мс ничего не пришло — это нормально
                }

                long now = System.currentTimeMillis();
                double dt = Math.min(0.1, (now - lastLoop) / 1000.0);
                lastLoop = now;

                // 2) Ручное управление или команды "мозга"
                boolean manual = gamepad1.left_bumper;
                double wantL, wantR;
                if (manual) {
                    wantL = -gamepad1.left_stick_y;
                    wantR = -gamepad1.right_stick_y;
                    failsafe = false;
                } else {
                    failsafe = (now - lastCmdMs) > FAILSAFE_MS;
                    if (failsafe) {
                        wantL = 0;
                        wantR = 0;
                    } else {
                        wantL = targetL / 100.0;
                        wantR = targetR / 100.0;
                    }
                }
                wantL = clamp(wantL, -1, 1) * MAX_POWER;
                wantR = clamp(wantR, -1, 1) * MAX_POWER;

                // 3) Плавный разгон/торможение (бережём редукторы и не раскачиваем лодку)
                double step = RAMP_PER_S * dt;
                curL += clamp(wantL - curL, -step, step);
                curR += clamp(wantR - curR, -step, step);
                left.setPower(curL);
                right.setPower(curR);
                if (collector != null) collector.setPower(collectorOn && !failsafe ? COLLECTOR_POWER : 0);

                // 4) Тревога: мигаем красным, вибрация геймпада
                int color;
                if (alarmOn) color = ((now / 250) % 2 == 0) ? 0xFFFF0000 : 0xFF000000;
                else if (failsafe && !manual) color = 0xFFFFA000;   // жёлтый: нет команд
                else if (manual) color = 0xFF0000FF;                // синий: ручное управление
                else color = 0xFF00FF00;                            // зелёный: автопилот
                for (LynxModule hub : hubs) hub.setConstant(color);
                if (alarmOn && now - lastRumble > 1000) {
                    gamepad1.rumble(500);
                    lastRumble = now;
                }

                // 5) Статус "мозгу"
                if (replyAddr != null && now - lastStatus >= STATUS_MS) {
                    lastStatus = now;
                    double volts = batteries.isEmpty() ? Double.NaN : batteries.get(0).getVoltage();
                    String vb = Double.isNaN(volts) ? "nan" : String.format(java.util.Locale.US, "%.2f", volts);
                    String st = "T,nan,nan,0,nan,nan," + vb + "\n";
                    byte[] out = st.getBytes(StandardCharsets.US_ASCII);
                    try {
                        sock.send(new DatagramPacket(out, out.length, replyAddr, replyPort));
                    } catch (IOException e) {
                        // "мозг" отключился от Wi-Fi — не страшно, failsafe остановит моторы
                    }
                }

                // 6) Экран Driver Station (не чаще 5 раз в секунду)
                if (now - lastTelemetry >= 200) {
                    lastTelemetry = now;
                    if (alarmOn) telemetry.addLine("!!!!! ТРЕВОГА: ЧЕЛОВЕК В ВОДЕ !!!!!");
                    telemetry.addData("Режим", manual ? "РУЧНОЙ (LB)" : (failsafe ? "СТОП: нет команд" : "автопилот"));
                    telemetry.addData("Моторы L / R", "%d%% / %d%%", Math.round(curL * 100), Math.round(curR * 100));
                    telemetry.addData("Сборщик", collectorOn ? "ВКЛ" : "выкл");
                    telemetry.addData("Мозг", replyAddr == null ? "не подключён" : replyAddr.getHostAddress());
                    telemetry.addData("Пакетов / ошибок", "%d / %d", packets, badLines);
                    telemetry.update();
                }
            }
        } finally {
            left.setPower(0);
            right.setPower(0);
            if (collector != null) collector.setPower(0);
            sock.close();
        }
    }

    /** Разбор одной строки протокола — так же, как vision/protocol.py parse_line(). */
    private void handleLine(String line) {
        if (line.isEmpty()) return;
        String[] parts = line.split(",");
        String kind = parts[0].toUpperCase();
        try {
            if (kind.equals("M") && parts.length == 3) {
                targetL = (int) clamp(Integer.parseInt(stripPrefix(parts[1], "L")), -100, 100);
                targetR = (int) clamp(Integer.parseInt(stripPrefix(parts[2], "R")), -100, 100);
                lastCmdMs = System.currentTimeMillis();
                return;
            }
            if (kind.equals("L") && parts.length == 2) {
                int level = Integer.parseInt(parts[1].trim());   // подводного света у хаба нет
                if (level >= 0 && level <= 100) return;
            }
            if ((kind.equals("C") || kind.equals("A")) && parts.length == 2
                    && (parts[1].equals("0") || parts[1].equals("1"))) {
                if (kind.equals("C")) collectorOn = parts[1].equals("1");
                else alarmOn = parts[1].equals("1");
                return;
            }
            if (kind.equals("S") && parts.length == 1) {
                targetL = 0;
                targetR = 0;
                curL = 0;     // стоп — сразу, без плавности
                curR = 0;
                collectorOn = false;
                lastCmdMs = System.currentTimeMillis();
                return;
            }
        } catch (NumberFormatException ignored) {
            // упадём ниже в счётчик ошибок
        }
        badLines++;
    }

    /** "L60" -> "60" (старый вид протокола), "60" -> "60". */
    private static String stripPrefix(String s, String prefix) {
        s = s.trim();
        return s.toUpperCase().startsWith(prefix) ? s.substring(1) : s;
    }

    private static double clamp(double v, double lo, double hi) {
        return Math.max(lo, Math.min(hi, v));
    }
}
