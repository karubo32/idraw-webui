// iDraw paper roller for Arduino Uno.
// Based on penproter_raspi_serial.ino (2024-08-31).
// Changes: baud 19200 -> 115200 to match AxiDrawController.py, and trim() the command.
// 2026-12-03: DRV8825 EN on D4. The driver is powered only while rolling,
//             so the motor no longer heats up while idle.
// 2026-12-18: direction reversed (DIR inverted); "roll <steps>" sets the amount
//             (the web UI sends it from its settings; a negative value rolls backwards).
//
// Protocol: Raspberry Pi sends "roll\n" (2000 steps) or "roll <steps>\n";
// after the move the Uno replies "complete".
#include <AccelStepper.h>

const int EN_PIN = 4;             // DRV8825 EN (active LOW)
const long DEFAULT_STEPS = 2000;  // for a plain "roll"

AccelStepper stepper(1, 9, 7);  // DRIVER mode: STEP = D9, DIR = D7

void setup() {
  stepper.setMaxSpeed(1000);
  stepper.setAcceleration(1000);
  stepper.setEnablePin(EN_PIN);
  stepper.setPinsInverted(true, false, true);   // DIR inverted (feed direction), EN active LOW
  stepper.disableOutputs();                     // idle = no current
  Serial.begin(115200);
}

void loop() {
  if (Serial.available() > 0) {
    String command = Serial.readStringUntil('\n');
    command.trim();
    if ((command == "roll" || command.startsWith("roll ")) && (stepper.distanceToGo() == 0)) {
      long steps = DEFAULT_STEPS;
      if (command.length() > 5) steps = command.substring(5).toInt();
      if (steps == 0) {
        Serial.println("complete");
      } else {
        stepper.enableOutputs();  // power the coils just before moving
        delay(2);
        stepper.move(steps);
        stepper.setSpeed(1000);
      }
    }
  }

  stepper.runSpeedToPosition();

  if (stepper.distanceToGo() == 0 && stepper.currentPosition() != 0) {
    delay(50);                  // let the rotor settle
    stepper.disableOutputs();   // cut the current while idle
    Serial.println("complete");
    stepper.setCurrentPosition(0);
  }
}
