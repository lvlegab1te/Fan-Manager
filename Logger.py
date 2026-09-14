import os
from datetime import datetime


class Logger:
    def __init__(self, filePath, fileName, maxFileSize, logsToKeep):
        self._logsToKeep = int(logsToKeep)
        self._maxFileSize = int(maxFileSize)
        self._filePath = filePath
        self._fileName = fileName
        self.logFile = open(self._logPath(), 'a+')

    def _logPath(self, suffix=""):
        return os.path.join(self._filePath, f"{self._fileName}{suffix}")

    def write(self, message, startWith = "datetime",  endWith = "\n"):
        self.CheckFile()

        logline = ""
        if (startWith == "datetime"):
            logline = logline + str(datetime.now().strftime('%Y-%m-%d %H:%M:%S')) + f"{message}"
        elif (startWith == ""):
            logline = message
        else:
            logline = startWith + message

        if (endWith != ""):
            logline = logline + endWith

        self.logFile.write(logline)

        self.logFile.flush()

    def CheckFile(self):
        file_size = os.path.getsize(self._logPath())
        if (file_size > (self._maxFileSize * 1024 * 1024)):
            self.logFile.close()
            i = self._logsToKeep
            while i > 0:
                if (os.path.exists(self._logPath(i))):
                    if (i == self._logsToKeep):
                        os.remove(self._logPath(i))
                    else:
                        os.rename(self._logPath(i), self._logPath(i+1))
                i = i-1

            os.rename(self._logPath(), self._logPath(1))
            self.logFile = open(self._logPath(), 'a+')


    def Dispose(self):
        self.logFile.close()
