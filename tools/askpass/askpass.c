#include <windows.h>

static int fail(const char *message, DWORD size)
{
    DWORD written;
    WriteFile(GetStdHandle(STD_ERROR_HANDLE), message, size, &written, NULL);
    return 2;
}

#define FAIL(message) fail("coglink-askpass: " message "\r\n", \
                           sizeof("coglink-askpass: " message "\r\n") - 1)

int wmain(void)
{
    WCHAR password[1025];
    char output[1026];
    DWORD length = GetEnvironmentVariableW(L"COGLINK_SSH_PASSWORD", password, 1025);
    if (!length)
        return FAIL("password is missing or empty");
    if (length >= 1025)
        return FAIL("password exceeds 1024 UTF-8 bytes");

    int size = WideCharToMultiByte(CP_UTF8, WC_ERR_INVALID_CHARS, password,
                                   (int)length, output, 1024, NULL, NULL);
    if (!size)
        return FAIL("password is invalid UTF-16 or exceeds 1024 UTF-8 bytes");
    output[size++] = '\r';
    output[size++] = '\n';
    DWORD written;
    if (!WriteFile(GetStdHandle(STD_OUTPUT_HANDLE), output, size, &written, NULL)
        || written != (DWORD)size)
        return FAIL("could not write password to stdout");
    return 0;
}
