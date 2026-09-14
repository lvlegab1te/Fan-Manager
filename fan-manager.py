#!/usr/bin/python3

import glob
import time
import configparser
import argparse
import os
import subprocess
from Logger import Logger

from os.path import exists

manualFanControl = False
daily_list = []                     # length =  86400 / pollinterval
recent_list = []                    # length =  recent_list_time / pollinterval

## Temp : fanspeed %
tempMap = {}

config = None
log = None

def run_ipmi(cmd):
    try:
        result = subprocess.run(cmd, capture_output=True, text=True)
    except OSError as e:
        if (log is not None):
            log.write(f" Failed to run ipmitool: {' '.join(cmd)} - {e}")
        return False
    if (result.returncode != 0):
        if (log is not None):
            log.write(f" ipmitool command failed ({result.returncode}): {' '.join(cmd)} - {result.stderr.strip()}")
    return result.returncode == 0

def FanControlSwitch(enable):
    global manualFanControl
    if(enable):
        if(manualFanControl == False):
            if run_ipmi(["ipmitool", "raw", "0x30", "0x30", "0x01", "0x00"]):
                manualFanControl = True
    else:
        run_ipmi(["ipmitool", "raw", "0x30", "0x30", "0x01", "0x01"])
        manualFanControl = False

def get_cpu_temp(tempType):
    cpu_temps = []
    for x in glob.glob("/sys/class/thermal/thermal_zone[0-9]/temp"):
        tempFile = open(x)
        cpu_temps.append(int(tempFile.read().strip('\n')))
        tempFile.close()

    if not cpu_temps:
        raise RuntimeError("No thermal zones found under /sys/class/thermal/thermal_zone[0-9]/temp")

    if (tempType == "Max"):
        temp = int(max(cpu_temps)/1000)
    elif ( tempType == "Avg" ):
        temp = int((sum(cpu_temps)/1000)/len(cpu_temps))

    if (len(daily_list) >= (86400/pollInterval)):
        daily_list.pop()
    daily_list.insert(0, temp)

    if (len(recent_list) >= (recent_list_time/pollInterval)):
        recent_list.pop()
    recent_list.insert(0, temp)


    return temp

def setFanSpeed(speed):
    global currentSpeed
    FanControlSwitch(True)
    if run_ipmi(["ipmitool", "raw", "0x30", "0x30", "0x02", "0xff", hex(speed)]):
        currentSpeed = speed

def loadTempMap(filePath):
    global tempMap
    with open(filePath, 'r') as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            key, value = line.split(',')
            tempMap[key.strip()] = int(value.strip())

def handle_cleanup():
    ## Attempt to revert fans to system control - this is not always called depending on how the program exits
    FanControlSwitch(False)
    if (log != None):
        log.Dispose()

def TempMap_Handler(temp):
    newSpeed = tempMap[str(temp)]
    if ( newSpeed != currentSpeed ):
        log.write(f" Temp :{temp} - Setting Fan Speed {newSpeed}%")
        setFanSpeed(newSpeed)
    else:
        log.write(f" Temp :{temp} - Fan Speed {newSpeed}% not changed")

def TargetTempWithBuffer_Handler(temp):
    global log
    targetTemp = config.getint("TargetTempWithBuffer","TargetTemp")
    buffer = config.getint("TargetTempWithBuffer","Buffer")
    minFanSpeed = config.getint("System","MinFanSpeed")

    newSpeed = -1
    if (shiftby == "distance"):
        shift = abs(targetTemp - temp)
    else:
        shift = 1
    ## Temp Higher than target + buffer - Raise fan speed
    if (temp > (targetTemp + buffer)):
        if (currentSpeed < 100 ):
            newSpeed = currentSpeed + shift
    ## Temp Lower than target - buffer - Lower fan speed
    elif (temp < (targetTemp - buffer)):
        if (currentSpeed > minFanSpeed ):
            newSpeed = currentSpeed - shift

    ## if newspeed not set it must be in range so do nothing
    ## Set fan speed to new speed value (also updates currentspeed)
    if (newSpeed == -1):
        #do nothing
        log.write(f" Temp: {temp}\tFan Speed: {currentSpeed}",endWith="")
    else:
        newSpeed = max(minFanSpeed, min(100, newSpeed))
        setFanSpeed(newSpeed)
        log.write(f" Temp: {temp}\tFan Speed: {currentSpeed}",endWith="")



def main():
    
    ## Load Args
    parser = argparse.ArgumentParser(description='Fan Manager for Dell Servers.')
    parser.add_argument('--ControlType', '-T', default=None,
                        choices=['TargetTempWithBuffer', 'TempMap'], help='Control Type (overrides config file)')
    parser.add_argument('--ConfigFile', '-C', default='/etc/fan-manager/conf.d/default.conf',
                        help='Path to Configuration File')
    parser.add_argument('--TemperatureCalculation', '-A', default=None,
                        choices=['Max', 'Avg'], help='Value to use for Temperature calculation (overrides config file)')

    args = parser.parse_args()

    try:
        ## Load Config
        global config
        global log
        global currentSpeed
        global pollInterval
        global recent_list_time
        global shiftby
        global statslog

        if (not exists(args.ConfigFile)):
            print(f"Can not access {args.ConfigFile} or it does not exist")
            return

        try:
            config = configparser.ConfigParser()
            config.read_file(open(args.ConfigFile))

            if args.ControlType:
                config["System"]["ControlType"] = args.ControlType
            if args.TemperatureCalculation:
                config["System"]["TemperatureCalculation"] = args.TemperatureCalculation

            log = Logger(filePath=config["Logging"]["LogDirectory"], fileName=config["Logging"]["LogName"], maxFileSize=config["Logging"]["MaxLogSize"], logsToKeep=config["Logging"]["LogFilesToKeep"])
            log.write(" Starting Fan Manager\n")

            if (config.getboolean("Logging","CollectStats")):
                statslog = Logger(filePath=config["Logging"]["StatsDirectory"], fileName=config["Logging"]["StatsName"], maxFileSize=config["Logging"]["StatsMaxLogSize"], logsToKeep=config["Logging"]["StatsLogFilesToKeep"])

            pollInterval = config.getint("System","PollInterval")
            currentSpeed = config.getint("System","StartupSpeed")
            recent_list_time = config.getint("System","RecentTime")
            shiftby = config["TargetTempWithBuffer"]["ShiftBy"]

            if config["System"]["ControlType"] == "TempMap":
                tempMapPath = config["TempMap"]["TempMapPath"]
                if not exists(tempMapPath):
                    print(f"Can not access {tempMapPath} or it does not exist")
                    return
                loadTempMap(tempMapPath)
        except (configparser.Error, KeyError, ValueError) as e:
            print(f"Invalid configuration in {args.ConfigFile}: {e}")
            return

        ## Set Fan control to manual
        FanControlSwitch(True)
        exit = False
        while (not exit):
            time.sleep(pollInterval)
            temp = get_cpu_temp(config["System"]["TemperatureCalculation"])
            if(temp > config.getint("System","HighTempCutOff")):
                log.write(" Temp too high! Disabling Manual Fan Control\n")
                FanControlSwitch(False)
            else:
                ## Re-engage manual control even when no speed change is needed, so we
                ## don't stay stuck on system/BIOS control after a HighTempCutOff event.
                FanControlSwitch(True)
                match config["System"]["ControlType"]:
                    case "TargetTempWithBuffer":
                        TargetTempWithBuffer_Handler(temp)
                    case "TempMap":
                        TempMap_Handler(temp)

            average_24 = round(sum(daily_list) / len(daily_list),2)
            average_recent = round(sum(recent_list) / len(recent_list),2)
            log.write(f"\t24hr Avg: {average_24}\t{int(recent_list_time/60)}min Avg: {average_recent}", startWith="")
            if (config.getboolean("Logging","CollectStats")):
                statslog.write(f",{currentSpeed},{temp}")
                    
    finally:
        handle_cleanup()



if __name__ == "__main__":
    main()
