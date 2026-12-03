// iDraw paper roller for Arduino Uno.
// Based on penproter_raspi_serial.ino (2024-08-31).
// Changes: baud 19200 -> 115200 to match AxiDrawController.py, and trim() the command.
// 2026-12-03: DRV8825 EN on D4. The driver is powered only while rolling,
//             so the motor no longer heats up while idle.
//
// Protocol: Raspberry Pi sends "roll\n"; the stepper advances 2000 steps,
// then the Uno replies "complete".
#include <AccelStepper.h>

const int EN_PIN = 4;           // DRV8825 EN (active LOW)

AccelStepper stepper(1, 9, 7);  // DRIVER mode: STEP = D9, DIR = D7

void setup() {
  stepper.setMaxSpeed(1000);
  stepper.setAcceleration(1000);
  stepper.setEnablePin(EN_PIN);
  stepper.setPinsInverted(false, false, true);  // EN is active LOW
  stepper.disableOutputs();                     // idle = no current
  Serial.begin(115200);
}

void loop() {
  if (Serial.available() > 0) {
    String command = Serial.readStringUntil('\n');
    command.trim();
    if (command.equals("roll") && (stepper.distanceToGo() == 0)) {
      stepper.enableOutputs();  // power the coils just before moving
      delay(2);
      stepper.move(2000);
      stepper.setSpeed(1000);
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
